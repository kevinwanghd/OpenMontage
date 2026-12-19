// risk:untested reason:"科普视频项目的 Remotion 手写合成源码，已由成片 frame_sweep 机械质检与人工抽帧验证，无独立单元测试" owner:@kevin reviewed:2026-12-19
import React from "react";
import {
  AbsoluteFill,
  CalculateMetadataFunction,
  Img,
  interpolate,
  random,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";

// ----------------------------------------------------------------------------
// Hand-authored atelier composition for "why-blood-red-or-blue".
// No imports from the stock remotion-composer/src registry.
// Engine knowledge only: react + remotion primitives.
// ----------------------------------------------------------------------------

export interface SceneMark {
  id: string;
  start_seconds: number;
  end_seconds: number;
}

export interface SceneProps {
  [key: string]: unknown;
  fps: number;
  width: number;
  height: number;
  durationSeconds: number;
  cues: Record<string, number>;
  scenes: SceneMark[];
  images: Record<string, string>;
}

interface LocalProps {
  f: number;
  fps: number;
  cues: Record<string, number>;
  images: Record<string, string>;
  start: number;
  end: number;
}

const C = {
  bg: "#062a3a",
  bgDeep: "#031b28",
  teal: "#16c7c1",
  tealSoft: "#7fe8e0",
  coral: "#ff7a45",
  coralDeep: "#e85a2a",
  cream: "#fff8ec",
  gold: "#ffd166",
  red: "#ff5a5a",
  blue: "#4aa8ff",
  ink: "#0a1e2a",
  gray: "#5d707a",
  shell: "#6f8064",
  shellDark: "#2f4a44",
};

const FONT = '"Microsoft YaHei", "Noto Sans SC", "PingFang SC", sans-serif';
const NUMFONT = '"Arial Rounded MT Bold", "Microsoft YaHei", sans-serif';

const FALLBACK: Record<string, SceneMark> = {
  "sc-01": { id: "sc-01", start_seconds: 0, end_seconds: 9.0 },
  "sc-02": { id: "sc-02", start_seconds: 9.0, end_seconds: 13.8 },
  "sc-03": { id: "sc-03", start_seconds: 13.8, end_seconds: 19.5 },
  "sc-04": { id: "sc-04", start_seconds: 19.5, end_seconds: 30.9 },
  "sc-05": { id: "sc-05", start_seconds: 30.9, end_seconds: 44.9 },
  "sc-06": { id: "sc-06", start_seconds: 44.9, end_seconds: 47.0 },
  "sc-07": { id: "sc-07", start_seconds: 47.0, end_seconds: 50.41 },
  "sc-08": { id: "sc-08", start_seconds: 50.41, end_seconds: 62.0 },
  "sc-09": { id: "sc-09", start_seconds: 62.0, end_seconds: 73.2 },
  "sc-10": { id: "sc-10", start_seconds: 73.2, end_seconds: 78.11 },
  "sc-11": { id: "sc-11", start_seconds: 78.11, end_seconds: 88.3 },
  "sc-12": { id: "sc-12", start_seconds: 88.3, end_seconds: 100.38 },
  "sc-13": { id: "sc-13", start_seconds: 100.38, end_seconds: 115.5 },
  "sc-14": { id: "sc-14", start_seconds: 115.5, end_seconds: 123.0 },
  "sc-15": { id: "sc-15", start_seconds: 123.0, end_seconds: 127.34 },
  "sc-16": { id: "sc-16", start_seconds: 127.34, end_seconds: 140.0 },
  "sc-17": { id: "sc-17", start_seconds: 140.0, end_seconds: 148.53 },
  "sc-18": { id: "sc-18", start_seconds: 148.53, end_seconds: 156.0 },
  "sc-19": { id: "sc-19", start_seconds: 156.0, end_seconds: 164.8 },
  "sc-20": { id: "sc-20", start_seconds: 164.8, end_seconds: 174.2 },
};

// ---------------------------------------------------------------------------
// cue-driven motion helpers (all cue times come from props.cues / cue_map.json)
// ---------------------------------------------------------------------------

const clamp01 = (v: number) => Math.max(0, Math.min(1, v));

const popAt = (
  f: number,
  fps: number,
  sec: number | undefined,
  delayFrames = 0,
  opts: { y?: number; from?: number; damping?: number; stiffness?: number } = {},
): React.CSSProperties => {
  const { y = 36, from = 0.84, damping = 11.5, stiffness = 145 } = opts;
  const cf = Math.round((sec ?? 0) * fps) + delayFrames;
  const a = f - cf;
  if (a <= 0) {
    return { opacity: 0, transform: `translateY(${y}px) scale(${from})` };
  }
  const s = spring({ frame: a, fps, config: { damping, mass: 0.6, stiffness } });
  const op = interpolate(a, [0, Math.min(6, Math.max(2, fps * 0.18))], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return { opacity: op, transform: `translateY(${(1 - s) * y}px) scale(${from + (1 - from) * s})` };
};

const pop = (
  f: number,
  fps: number,
  cueSec: number | undefined,
  delayFrames = 0,
  opts: { y?: number; from?: number; damping?: number; stiffness?: number } = {},
) => popAt(f, fps, cueSec, delayFrames, opts);

const prog = (f: number, fps: number, startSec: number, durSec: number): number =>
  clamp01((f - Math.round(startSec * fps)) / Math.max(1, durSec * fps));

const cueOpacity = (f: number, fps: number, cueSec: number | undefined, onsetFrames = 6): number => {
  const cf = Math.round((cueSec ?? 0) * fps);
  return interpolate(f - cf, [0, onsetFrames], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
};

// ---------------------------------------------------------------------------
// small hand-built primitives
// ---------------------------------------------------------------------------

const Drop: React.FC<{ size: number; color?: string; style?: React.CSSProperties; glow?: boolean; pale?: boolean }> = ({
  size,
  color = C.blue,
  style,
  glow = false,
  pale = false,
}) => (
  <svg
    width={size}
    height={size * 1.28}
    viewBox="0 0 100 128"
    style={{
      overflow: "visible",
      filter: glow ? `drop-shadow(0 0 26px ${color})` : undefined,
      ...style,
    }}
  >
    <path
      d="M50 6 C50 6 90 58 90 84 C90 105 72 121 50 121 C28 121 10 105 10 84 C10 58 50 6 50 6 Z"
      fill={pale ? "rgba(255,248,236,0.82)" : color}
      stroke={pale ? "rgba(74,168,255,0.5)" : "none"}
      strokeWidth={pale ? 3 : 0}
    />
    <ellipse cx="34" cy="82" rx="9" ry="16" fill="#ffffff" opacity={pale ? 0.55 : 0.3} transform="rotate(18 34 82)" />
  </svg>
);

const Star: React.FC<{ size: number; color?: string; style?: React.CSSProperties }> = ({ size, color = C.gold, style }) => (
  <svg width={size} height={size} viewBox="0 0 100 100" style={style}>
    <path d="M50 4 L61 36 L95 38 L68 59 L78 92 L50 73 L22 92 L32 59 L5 38 L39 36 Z" fill={color} />
  </svg>
);

const HeartIcon: React.FC<{ size: number; color?: string; style?: React.CSSProperties }> = ({ size, color = C.coral, style }) => (
  <svg width={size} height={size * 0.92} viewBox="0 0 100 92" style={style}>
    <path d="M50 84 C50 84 8 58 8 30 C8 14 20 4 34 4 C43 4 48 10 50 16 C52 10 57 4 66 4 C80 4 92 14 92 30 C92 58 50 84 50 84 Z" fill={color} />
    <path d="M26 26 C30 16 42 12 50 22" stroke="#ffffff" strokeWidth="6" fill="none" opacity="0.35" strokeLinecap="round" />
  </svg>
);

const Pill: React.FC<{
  children: React.ReactNode;
  bg?: string;
  color?: string;
  border?: string;
  size?: number;
  style?: React.CSSProperties;
  icon?: React.ReactNode;
}> = ({ children, bg = "rgba(6,42,58,0.86)", color = C.cream, border = C.teal, size = 48, style, icon }) => (
  <div
    style={{
      display: "inline-flex",
      alignItems: "center",
      gap: 18,
      padding: "18px 36px",
      borderRadius: 999,
      background: bg,
      color,
      border: `4px solid ${border}`,
      fontSize: size,
      fontWeight: 800,
      fontFamily: FONT,
      lineHeight: 1.05,
      boxShadow: "0 14px 36px rgba(0,0,0,0.28)",
      ...style,
    }}
  >
    {icon}
    <span>{children}</span>
  </div>
);

const Scrim: React.FC<{ kind?: "left" | "top" | "full" | "right" }> = ({ kind = "left" }) => {
  const bg =
    kind === "left"
      ? "linear-gradient(90deg, rgba(3,27,40,0.93) 0%, rgba(3,27,40,0.68) 38%, rgba(3,27,40,0.08) 70%, rgba(3,27,40,0.34) 100%)"
      : kind === "right"
        ? "linear-gradient(270deg, rgba(3,27,40,0.93) 0%, rgba(3,27,40,0.66) 38%, rgba(3,27,40,0.08) 70%, rgba(3,27,40,0.34) 100%)"
        : kind === "top"
          ? "linear-gradient(180deg, rgba(3,27,40,0.8) 0%, rgba(3,27,40,0.16) 35%, rgba(3,27,40,0.12) 65%, rgba(3,27,40,0.74) 100%)"
          : "radial-gradient(1200px 700px at 50% 45%, rgba(3,27,40,0.08) 0%, rgba(3,27,40,0.66) 100%)";
  return <AbsoluteFill style={{ background: bg }} />;
};

const Photo: React.FC<{
  src: string;
  scale?: number;
  tx?: number;
  ty?: number;
  opacity?: number;
  filter?: string;
}> = ({ src, scale = 1.04, tx = 0, ty = 0, opacity = 1, filter }) => (
  <AbsoluteFill style={{ opacity }}>
    <Img
      src={staticFile(src)}
      style={{
        width: "100%",
        height: "100%",
        objectFit: "cover",
        filter,
        transform: `scale(${scale}) translate(${tx}px, ${ty}px)`,
      }}
    />
  </AbsoluteFill>
);

// Hand-drawn horseshoe crab (replaces rejected generated image).
// Anatomy: horseshoe carapace, two eyes, five pairs of walking legs, long sword telson.
const HorseshoeCrab: React.FC<{ size: number; glow?: boolean; flip?: boolean; style?: React.CSSProperties }> = ({
  size,
  glow = true,
  flip = false,
  style,
}) => (
  <svg
    width={size}
    height={(size * 240) / 340}
    viewBox="0 0 340 240"
    style={{ overflow: "visible", transform: flip ? "scaleX(-1)" : undefined, ...style }}
  >
    <defs>
      <radialGradient id="hc-glow" cx="50%" cy="55%" r="55%">
        <stop offset="0%" stopColor={C.blue} stopOpacity="0.55" />
        <stop offset="100%" stopColor={C.blue} stopOpacity="0" />
      </radialGradient>
    </defs>
    <ellipse cx="170" cy="140" rx="160" ry="92" fill="url(#hc-glow)" opacity={glow ? 1 : 0.35} />
    {[0, 1, 2, 3, 4].map((i) => (
      <g key={i} stroke="#3f5e55" strokeWidth="9" strokeLinecap="round" fill="none">
        <path d={`M ${112 + i * 24} 136 Q ${96 + i * 24} 176 ${82 + i * 27} 196`} />
        <path d={`M ${190 + i * 4} 136 Q ${216 + i * 17} 174 ${232 + i * 13} 196`} />
      </g>
    ))}
    <path d="M 250 108 L 334 92 L 340 97 L 256 124 Z" fill="#8b7b57" stroke="#4a4030" strokeWidth="3" strokeLinejoin="round" />
    <path
      d="M 42 128 C 42 66 98 32 170 32 C 242 32 298 66 298 128 C 298 140 288 147 273 143 C 228 132 112 132 67 143 C 52 147 42 140 42 128 Z"
      fill={C.shell}
      stroke={C.shellDark}
      strokeWidth="6"
    />
    <path d="M 88 112 C 100 74 134 54 170 54 C 206 54 240 74 252 112" fill="none" stroke="#9db08e" strokeWidth="6" opacity="0.7" />
    <ellipse cx="170" cy="103" rx="36" ry="17" fill="#869b76" opacity="0.55" />
    <circle cx="132" cy="77" r="8" fill="#12262c" />
    <circle cx="208" cy="77" r="8" fill="#12262c" />
    <circle cx="129" cy="74" r="2.6" fill="#ffffff" />
    <circle cx="205" cy="74" r="2.6" fill="#ffffff" />
  </svg>
);

const FishIcon: React.FC<{ size: number; color?: string; style?: React.CSSProperties }> = ({ size, color = C.tealSoft, style }) => (
  <svg width={size} height={size * 0.6} viewBox="0 0 100 60" style={style}>
    <path d="M8 30 C24 10 56 8 78 30 C56 52 24 50 8 30 Z" fill={color} />
    <path d="M76 30 L96 12 L96 48 Z" fill={color} />
    <circle cx="28" cy="27" r="3.5" fill={C.ink} />
  </svg>
);

const BirdIcon: React.FC<{ size: number; color?: string; style?: React.CSSProperties }> = ({ size, color = C.coral, style }) => (
  <svg width={size} height={size * 0.7} viewBox="0 0 100 70" style={style}>
    <path d="M8 36 C22 22 40 24 50 36 C60 24 78 22 92 36 C78 34 64 42 50 52 C36 42 22 34 8 36 Z" fill={color} />
  </svg>
);

const MammalIcon: React.FC<{ size: number; color?: string; style?: React.CSSProperties }> = ({ size, color = C.gold, style }) => (
  <svg width={size} height={size * 0.66} viewBox="0 0 100 66" style={style}>
    <ellipse cx="46" cy="38" rx="34" ry="19" fill={color} />
    <circle cx="78" cy="26" r="14" fill={color} />
    <path d="M68 15 L64 3 L76 12 Z" fill={color} />
    <path d="M82 14 L86 2 L90 15 Z" fill={color} />
    <circle cx="82" cy="24" r="2.8" fill={C.ink} />
    <rect x="22" y="48" width="8" height="15" rx="4" fill={color} />
    <rect x="58" y="48" width="8" height="15" rx="4" fill={color} />
  </svg>
);

const VesselIcon: React.FC<{ size: number }> = ({ size }) => (
  <svg width={size} height={size * 0.8} viewBox="0 0 120 96">
    <path d="M8 48 C30 48 34 20 58 20 L112 20" stroke={C.coral} strokeWidth="16" fill="none" strokeLinecap="round" />
    <path d="M58 20 C76 20 82 50 112 50" stroke={C.blue} strokeWidth="12" fill="none" strokeLinecap="round" opacity="0.9" />
    <circle cx="86" cy="20" r="5" fill={C.cream} opacity="0.85" />
    <circle cx="96" cy="44" r="5" fill={C.cream} opacity="0.85" />
  </svg>
);

// ---------------------------------------------------------------------------
// persistent underwater stage
// ---------------------------------------------------------------------------

const BUBBLES = Array.from({ length: 20 }, (_, i) => ({
  x: random(`bub-x-${i}`) * 1920,
  size: 6 + random(`bub-s-${i}`) * 26,
  speed: 16 + random(`bub-v-${i}`) * 30,
  phase: random(`bub-p-${i}`) * 1180,
  op: 0.07 + random(`bub-o-${i}`) * 0.12,
}));

const SeaStage: React.FC<{ f: number; fps: number }> = ({ f, fps }) => {
  const t = f / fps;
  return (
    <AbsoluteFill style={{ background: `radial-gradient(1300px 860px at 66% 18%, #0d4d61 0%, ${C.bg} 54%, ${C.bgDeep} 100%)` }}>
      <svg width="1920" height="1080" style={{ position: "absolute", inset: 0, opacity: 0.35 }}>
        <defs>
          <linearGradient id="ray" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#7fe8e0" stopOpacity="0.34" />
            <stop offset="100%" stopColor="#7fe8e0" stopOpacity="0" />
          </linearGradient>
        </defs>
        <polygon points="1260,0 1500,0 1760,1080 1120,1080" fill="url(#ray)" opacity={0.5 + 0.2 * Math.sin(t * 0.4)} />
        <polygon points="620,0 760,0 880,1080 520,1080" fill="url(#ray)" opacity={0.32 + 0.12 * Math.sin(t * 0.33 + 1.4)} />
        <ellipse cx="420" cy="980" rx="620" ry="180" fill="#0b3a4a" opacity="0.55" />
        <ellipse cx="1560" cy="1020" rx="560" ry="170" fill="#0b3a4a" opacity="0.5" />
      </svg>
      {BUBBLES.map((b, i) => {
        const y = ((((b.phase - t * b.speed) % 1180) + 1180) % 1180) - 50;
        const wob = Math.sin(t * 0.8 + i) * 14;
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: b.x + wob,
              top: y,
              width: b.size,
              height: b.size,
              borderRadius: "50%",
              border: `2px solid rgba(255,248,236,${b.op + 0.16})`,
              background: "rgba(127,232,224,0.10)",
              boxShadow: "inset 0 0 8px rgba(255,255,255,0.25)",
            }}
          />
        );
      })}
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-01 · hook poster (red + blue drops)
// ---------------------------------------------------------------------------

const Sc01: React.FC<LocalProps> = ({ f, fps, cues, images, start, end }) => {
  const p = prog(f, fps, start, end - start);
  return (
    <AbsoluteFill>
      <Photo src={images.both} scale={1.05 + 0.06 * p} tx={-8 * p} />
      <Scrim kind="left" />
      <div style={{ position: "absolute", left: 110, top: 170, width: 1040 }}>
        <div style={{ ...pop(f, fps, cues.sc01_title, 0, { y: 46, from: 0.88 }), color: C.cream, fontFamily: FONT, fontWeight: 900, fontSize: 136, lineHeight: 1.06, letterSpacing: 3, textShadow: "0 14px 40px rgba(0,0,0,0.45)" }}>
          血为什么
        </div>
        <div style={{ ...pop(f, fps, cues.sc01_title, 5, { y: 56, from: 0.82 }), display: "flex", alignItems: "baseline", gap: 10, fontFamily: FONT, fontWeight: 900, fontSize: 150, lineHeight: 1.08 }}>
          <span style={{ color: C.red, textShadow: `0 0 36px ${C.red}88` }}>有红</span>
          <span style={{ color: C.cream }}>有</span>
          <span style={{ color: C.blue, textShadow: `0 0 36px ${C.blue}88` }}>蓝</span>
          <span style={{ color: C.cream }}>？</span>
        </div>
      </div>
      <div style={{ position: "absolute", left: 116, bottom: 150, display: "flex", gap: 36 }}>
        <div style={pop(f, fps, cues.sc01_red, 0, { y: 34, from: 0.7 })}>
          <Pill size={62} border={C.red} bg="rgba(6,42,58,0.88)" icon={<Drop size={44} color={C.red} glow />}>
            红血 · 铁工具
          </Pill>
        </div>
        <div style={pop(f, fps, cues.sc01_blue, 0, { y: 34, from: 0.7 })}>
          <Pill size={62} border={C.blue} bg="rgba(6,42,58,0.88)" icon={<Drop size={44} color={C.blue} glow />}>
            蓝血 · 铜工具
          </Pill>
        </div>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-02 · pure-type question card
// ---------------------------------------------------------------------------

const Sc02: React.FC<LocalProps> = ({ f, fps, cues }) => (
  <AbsoluteFill>
    <Scrim kind="full" />
    <div style={{ position: "absolute", inset: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 44 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 80 }}>
        <div style={pop(f, fps, cues.sc01_red, 0, { y: 30, from: 0.82 })}>
          <div style={{ width: 360, height: 270, borderRadius: 38, background: "rgba(255,90,90,0.16)", border: `6px solid ${C.red}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 10 }}>
            <Drop size={96} color={C.red} glow />
            <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 74, color: C.red }}>红血</div>
          </div>
        </div>
        <div style={{ ...pop(f, fps, cues.sc02_question, 0, { y: 0, from: 0.4 }), fontFamily: NUMFONT, fontWeight: 900, fontSize: 190, color: C.gold, textShadow: "0 10px 40px rgba(0,0,0,0.4)" }}>
          ?
        </div>
        <div style={pop(f, fps, cues.sc01_blue, 0, { y: 30, from: 0.82 })}>
          <div style={{ width: 360, height: 270, borderRadius: 38, background: "rgba(74,168,255,0.16)", border: `6px solid ${C.blue}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 10 }}>
            <Drop size={96} color={C.blue} glow />
            <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 74, color: C.blue }}>蓝血</div>
          </div>
        </div>
      </div>
      <div style={{ ...pop(f, fps, cues.sc02_question, 6, { y: 44, from: 0.78 }), textAlign: "center" }}>
        <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 54, color: C.tealSoft, letterSpacing: 6 }}>同样是送氧气</div>
        <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 104, color: C.cream, letterSpacing: 4, marginTop: 10 }}>为什么颜色不同？</div>
      </div>
    </div>
  </AbsoluteFill>
);

// ---------------------------------------------------------------------------
// sc-03 · red iron hero
// ---------------------------------------------------------------------------

const Sc03: React.FC<LocalProps> = ({ f, fps, cues, images, start, end }) => {
  const p = prog(f, fps, start, end - start);
  return (
    <AbsoluteFill>
      <Photo src={images.red} scale={1.04 + 0.06 * p} tx={10 * p} />
      <Scrim kind="left" />
      <div style={{ position: "absolute", left: 110, top: 190, width: 820 }}>
        <div style={pop(f, fps, cues.sc03_hemoglobin, 0, { y: 42, from: 0.84 })}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 124, color: C.red, textShadow: `0 0 34px ${C.red}66` }}>血红蛋白</div>
          <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 50, color: C.cream, marginTop: 14 }}>红血里的运氧搬运工</div>
        </div>
        <div style={{ ...pop(f, fps, cues.sc03_iron, 0, { y: 40, from: 0.72 }), marginTop: 54, display: "flex", alignItems: "center", gap: 26 }}>
          <div style={{ width: 150, height: 150, borderRadius: "50%", border: `8px solid ${C.coral}`, background: "rgba(255,122,69,0.2)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 84, color: C.coral, boxShadow: `0 0 40px ${C.coral}66` }}>
            Fe
          </div>
          <div>
            <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 84, color: C.cream }}>中心藏着铁</div>
            <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 44, color: C.tealSoft }}>抓住氧气 → 变红</div>
          </div>
        </div>
      </div>
      {[0, 1, 2, 3].map((i) => (
        <div
          key={i}
          style={{
            position: "absolute",
            left: 1280 + Math.sin(f / 30 + i * 1.7) * 90,
            top: 260 + i * 130 + Math.cos(f / 26 + i) * 36,
            width: 54 - i * 5,
            height: 54 - i * 5,
            borderRadius: "50%",
            border: `4px solid rgba(127,232,224,0.55)`,
            background: "rgba(127,232,224,0.12)",
            opacity: 0.8,
          }}
        />
      ))}
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-04 · molecular porters & not only humans
// ---------------------------------------------------------------------------

const Sc04: React.FC<LocalProps> = ({ f, fps, cues }) => {
  const fill = prog(f, fps, cues.sc04_iron_oxygen ?? 0, 0.9);
  return (
    <AbsoluteFill>
      <Scrim kind="full" />
      <div style={{ position: "absolute", left: 110, top: 110, right: 110 }}>
        <div style={pop(f, fps, cues.sc04_iron_oxygen, 0, { y: 40, from: 0.84 })}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 104, color: C.cream, textAlign: "center", letterSpacing: 4 }}>
            <span style={{ color: C.red }}>铁</span> + <span style={{ color: C.tealSoft }}>氧气</span> → <span style={{ color: C.red }}>变红</span>
          </div>
        </div>
        <div style={{ display: "flex", justifyContent: "center", alignItems: "center", gap: 44, marginTop: 70, position: "relative" }}>
          {[0, 1, 2, 3].map((i) => {
            const bob = Math.sin(f / 16 + i * 1.2) * 12;
            const col = fill > i * 0.15 ? C.red : "#7c8f98";
            return (
              <React.Fragment key={i}>
                <div style={{ transform: `translateY(${bob}px)`, display: "flex", flexDirection: "column", alignItems: "center", gap: 12 }}>
                  <div style={{ width: 148, height: 148, borderRadius: "50%", background: col, boxShadow: fill > i * 0.15 ? `0 0 34px ${C.red}88` : "none", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 54, color: "#ffffff" }}>
                    Fe
                  </div>
                  <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 34, color: fill > i * 0.15 ? C.red : "#8ba0a8" }}>{fill > i * 0.15 ? "红色" : "等待氧气"}</div>
                </div>
                {i < 3 && (
                  <div style={{ width: 86, height: 54, borderRadius: 27, border: `4px solid rgba(127,232,224,0.55)`, background: "rgba(127,232,224,0.12)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 34, color: C.tealSoft }}>
                    O₂
                  </div>
                )}
              </React.Fragment>
            );
          })}
        </div>
        <div style={{ ...pop(f, fps, cues.sc04_not_only_humans, 0, { y: 44, from: 0.8 }), marginTop: 84, display: "flex", flexDirection: "column", alignItems: "center", gap: 22 }}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 92, color: C.cream }}>不只人类</div>
          <div style={{ display: "flex", gap: 46, alignItems: "center" }}>
            <div style={{ display: "flex", alignItems: "center", gap: 14, fontFamily: FONT, fontWeight: 700, fontSize: 44, color: C.tealSoft }}><FishIcon size={110} />鱼</div>
            <div style={{ display: "flex", alignItems: "center", gap: 14, fontFamily: FONT, fontWeight: 700, fontSize: 44, color: C.coral }}><BirdIcon size={100} />鸟</div>
            <div style={{ display: "flex", alignItems: "center", gap: 14, fontFamily: FONT, fontWeight: 700, fontSize: 44, color: C.gold }}><MammalIcon size={100} />哺乳动物</div>
          </div>
        </div>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-05 · blue copper hero
// ---------------------------------------------------------------------------

const Sc05: React.FC<LocalProps> = ({ f, fps, cues, images, start, end }) => {
  const p = prog(f, fps, start, end - start);
  const pale = 1 - prog(f, fps, cues.sc05_turns_blue ?? 44.3, 0.7);
  return (
    <AbsoluteFill>
      <Photo src={images.blue} scale={1.04 + 0.06 * p} tx={8 * p} filter={`saturate(${1 - pale * 0.75}) brightness(${1 + pale * 0.12})`} />
      <AbsoluteFill style={{ background: "rgba(214,232,236," + (pale * 0.42).toFixed(3) + ")" }} />
      <Scrim kind="left" />
      <div style={{ position: "absolute", left: 110, top: 180, width: 860 }}>
        <div style={pop(f, fps, cues.sc05_hemocyanin, 0, { y: 42, from: 0.84 })}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 124, color: C.blue, textShadow: `0 0 34px ${C.blue}66` }}>血蓝蛋白</div>
          <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 50, color: C.cream, marginTop: 14 }}>蓝血里的运氧搬运工</div>
        </div>
        <div style={{ ...pop(f, fps, cues.sc05_copper, 0, { y: 40, from: 0.72 }), marginTop: 48, display: "flex", alignItems: "center", gap: 26 }}>
          <div style={{ width: 150, height: 150, borderRadius: "50%", border: `8px solid ${C.blue}`, background: "rgba(74,168,255,0.2)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 84, color: C.blue, boxShadow: `0 0 40px ${C.blue}66` }}>
            Cu
          </div>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 84, color: C.cream }}>中心是铜</div>
        </div>
        <div style={{ ...pop(f, fps, cues.sc05_turns_blue, 0, { y: 38, from: 0.78 }), marginTop: 52 }}>
          <Pill size={62} border={C.blue} bg="rgba(6,42,58,0.9)" icon={<Drop size={46} color={C.blue} glow />}>
            遇氧 → 才变成蓝色
          </Pill>
          <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 40, color: C.tealSoft, marginTop: 18, paddingLeft: 12 }}>没氧时：几乎没颜色</div>
        </div>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-06 · seawater myth bust
// ---------------------------------------------------------------------------

const Sc06: React.FC<LocalProps> = ({ f, fps, cues }) => (
  <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
    <Scrim kind="full" />
    <div style={{ display: "flex", alignItems: "center", gap: 70 }}>
      <div style={{ position: "relative", transform: "translateY(0px)" }}>
        <div style={pop(f, fps, cues.sc06_seawater, 0, { y: 30, from: 0.8 })}>
          <div style={{ width: 420, height: 300, borderRadius: 36, border: `6px solid ${C.tealSoft}`, background: "rgba(127,232,224,0.12)", display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 8 }}>
            <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 96, color: C.tealSoft }}>海水</div>
            <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 36, color: C.cream, opacity: 0.8 }}>染色？</div>
          </div>
        </div>
        <svg width="470" height="350" viewBox="0 0 470 350" style={{ position: "absolute", left: -25, top: -25, opacity: cueOpacity(f, fps, cues.sc06_seawater, 5), transform: `scale(${0.7 + 0.3 * prog(f, fps, cues.sc06_seawater ?? 45.04, 0.25)})` }}>
          <path d="M50 40 L420 310" stroke={C.coral} strokeWidth="26" strokeLinecap="round" />
          <path d="M420 40 L50 310" stroke={C.coral} strokeWidth="26" strokeLinecap="round" />
        </svg>
      </div>
      <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 16, ...pop(f, fps, cues.sc06_seawater, 5, { y: 32, from: 0.8 }) }}>
        <Drop size={180} color={C.blue} glow />
        <div style={{ width: 188, height: 188, borderRadius: "50%", border: `7px solid ${C.blue}`, display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 76, color: C.blue, background: "rgba(6,42,58,0.9)", marginTop: -54 }}>Cu</div>
      </div>
    </div>
    <div style={{ ...pop(f, fps, cues.sc06_seawater, 9, { y: 36, from: 0.8 }), marginTop: 40, fontFamily: FONT, fontWeight: 900, fontSize: 96, color: C.cream }}>
      不是海水染的
    </div>
  </AbsoluteFill>
);

// ---------------------------------------------------------------------------
// sc-07 · blue-blood family cards
// ---------------------------------------------------------------------------

const Sc07: React.FC<LocalProps> = ({ f, fps, cues, images }) => {
  const cards = [
    { key: "鲎", sub: "亮蓝色的血", img: null },
    { key: "章鱼", sub: "蓝色血滴", img: images.octopus },
    { key: "虾蟹", sub: "虾和蟹", img: images.crab },
  ];
  return (
    <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
      <Scrim kind="full" />
      <div style={{ ...pop(f, fps, cues.sc07_horseshoe, 0, { y: 34, from: 0.86 }), fontFamily: FONT, fontWeight: 900, fontSize: 92, color: C.cream, letterSpacing: 6, marginBottom: 48 }}>
        蓝血家族 · 都用<span style={{ color: C.blue }}>铜</span>工具
      </div>
      <div style={{ display: "flex", gap: 46 }}>
        {cards.map((c, i) => (
          <div key={c.key} style={pop(f, fps, cues.sc07_horseshoe, 4 + i * 5, { y: 44, from: 0.8 })}>
            <div style={{ width: 500, height: 440, borderRadius: 34, background: "rgba(6,42,58,0.86)", border: `5px solid ${i === 0 ? C.blue : C.teal}`, boxShadow: "0 20px 48px rgba(0,0,0,0.35)", display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 8, overflow: "hidden" }}>
              <div style={{ height: 250, display: "flex", alignItems: "center", justifyContent: "center" }}>
                {c.img ? (
                  <Img src={staticFile(c.img)} style={{ width: 430, height: 242, objectFit: "cover", borderRadius: 22 }} />
                ) : (
                  <HorseshoeCrab size={410} />
                )}
              </div>
              <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 72, color: i === 0 ? C.blue : C.cream, marginTop: 12 }}>{c.key}</div>
              <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 34, color: C.tealSoft }}>{c.sub}</div>
            </div>
          </div>
        ))}
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-08 · efficiency cups: 1 vs 1/4
// ---------------------------------------------------------------------------

const Sc08: React.FC<LocalProps> = ({ f, fps, cues }) => {
  const redFill = 0.08 + 0.92 * prog(f, fps, cues.sc08_same_blood ?? 50.71, 1.6);
  const blueFill = 0.02 + 0.23 * prog(f, fps, cues.sc08_quarter ?? 57.11, 1.1);
  return (
    <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
      <Scrim kind="full" />
      <div style={{ ...pop(f, fps, cues.sc08_same_blood, 0, { y: 34, from: 0.86 }), fontFamily: FONT, fontWeight: 900, fontSize: 88, color: C.cream, letterSpacing: 4 }}>
        同样多的血 · 多数血蓝蛋白大约
      </div>
      <div style={{ display: "flex", alignItems: "flex-end", gap: 150, marginTop: 54 }}>
        {[
          { label: "血红蛋白", num: "1", color: C.red, fill: redFill, cue: cues.sc08_same_blood, glow: false },
          { label: "血蓝蛋白", num: "1/4", color: C.blue, fill: blueFill, cue: cues.sc08_quarter, glow: true },
        ].map((c, i) => (
          <div key={c.label} style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 22 }}>
            <div style={{ position: "relative", width: 310, height: 430, border: `8px solid ${c.color}`, borderTop: "none", borderRadius: "0 0 46px 46px", overflow: "hidden", background: "rgba(6,42,58,0.72)", boxShadow: `0 0 34px ${c.color}44` }}>
              <div style={{ position: "absolute", left: 0, right: 0, bottom: 0, height: `${Math.round(c.fill * 100)}%`, background: `linear-gradient(180deg, ${c.color}dd, ${c.color}88)` }} />
              {[0.25, 0.5, 0.75].map((g) => (
                <div key={g} style={{ position: "absolute", left: 0, right: 0, bottom: `${g * 100}%`, height: 3, background: "rgba(255,248,236,0.28)" }} />
              ))}
              {c.glow && (
                <div style={{ position: "absolute", left: 0, right: 0, bottom: "25%", borderTop: `4px dashed ${C.cream}`, opacity: cueOpacity(f, fps, c.cue, 6) }} />
              )}
            </div>
            <div style={{ ...pop(f, fps, c.cue, i === 0 ? 8 : 0, { y: 36, from: 0.6 }), fontFamily: NUMFONT, fontWeight: 900, fontSize: c.num === "1/4" ? 132 : 124, color: c.color, lineHeight: 1, textShadow: `0 0 34px ${c.color}66` }}>
              {c.num}
            </div>
            <div style={{ ...pop(f, fps, c.cue, i === 0 ? 8 : 4, { y: 28, from: 0.82 }), fontFamily: FONT, fontWeight: 800, fontSize: 56, color: C.cream }}>{c.label}</div>
          </div>
        ))}
      </div>
      <div style={{ ...pop(f, fps, cues.sc08_quarter, 10, { y: 26, from: 0.85 }), fontFamily: FONT, fontWeight: 700, fontSize: 38, color: C.tealSoft, marginTop: 26 }}>
        同样多的血里，运氧本领的粗略对比
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-09 · environment selector ring (signature device) + cold crab/shrimp
// ---------------------------------------------------------------------------

const Sc09: React.FC<LocalProps> = ({ f, fps, cues, images, start }) => {
  const coldP = prog(f, fps, cues.sc09_cold_low_o2 ?? 66.61, 1.1);
  const cuOn = prog(f, fps, cues.sc09_blue_better ?? 69.43, 0.55);
  const tempAngle = -48 + 118 * coldP;
  const oxyAngle = -40 + 114 * coldP;
  const ringGlow = 0.35 + 0.65 * coldP;
  return (
    <AbsoluteFill>
      <Scrim kind="full" />
      <div style={{ position: "absolute", left: 90, top: 90, width: 760, display: "flex", flexDirection: "column", alignItems: "center" }}>
        <div style={{ ...pop(f, fps, cues.sc09_crustacean, 0, { y: 30, from: 0.84 }), fontFamily: FONT, fontWeight: 900, fontSize: 70, color: C.cream, letterSpacing: 2 }}>
          甲壳动物：<span style={{ color: C.coral }}>虾</span> · <span style={{ color: C.coral }}>蟹</span>
        </div>
        <svg width="620" height="620" viewBox="0 0 620 620" style={{ marginTop: 8 }}>
          <defs>
            <radialGradient id="sel-glow" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor={C.teal} stopOpacity={0.24 * ringGlow} />
              <stop offset="100%" stopColor={C.teal} stopOpacity="0" />
            </radialGradient>
          </defs>
          <circle cx="310" cy="310" r="268" fill="url(#sel-glow)" />
          <circle cx="310" cy="310" r="226" fill="none" stroke={C.teal} strokeWidth="12" opacity={0.4 + 0.5 * ringGlow} />
          <circle cx="310" cy="310" r="188" fill="rgba(6,42,58,0.72)" stroke="rgba(127,232,224,0.45)" strokeWidth="4" strokeDasharray="10 16" />
          {Array.from({ length: 24 }, (_, i) => {
            const a = (i * 15 * Math.PI) / 180;
            const r1 = 208;
            const r2 = 226;
            return <line key={i} x1={310 + Math.cos(a) * r1} y1={310 + Math.sin(a) * r1} x2={310 + Math.cos(a) * r2} y2={310 + Math.sin(a) * r2} stroke={C.tealSoft} strokeWidth="4" opacity="0.45" />;
          })}
          {/* temperature needle */}
          <g transform={`rotate(${tempAngle} 310 310)`}>
            <line x1="310" y1="310" x2="310" y2="166" stroke={C.coral} strokeWidth="10" strokeLinecap="round" />
            <circle cx="310" cy="166" r="12" fill={C.coral} />
          </g>
          {/* oxygen needle */}
          <g transform={`rotate(${oxyAngle} 310 310)`}>
            <line x1="310" y1="310" x2="310" y2="196" stroke={C.tealSoft} strokeWidth="10" strokeLinecap="round" />
            <circle cx="310" cy="196" r="12" fill={C.tealSoft} />
          </g>
          <circle cx="310" cy="310" r="20" fill={C.cream} stroke={C.bg} strokeWidth="6" />
          <text x="310" y="62" textAnchor="middle" fill={C.coral} fontSize="32" fontWeight="800" fontFamily={FONT}>温度</text>
          <text x="310" y="586" textAnchor="middle" fill={C.tealSoft} fontSize="32" fontWeight="800" fontFamily={FONT}>氧气</text>
          <g opacity={0.35 + 0.65 * coldP}>
            <rect x="112" y="286" width="126" height="82" rx="18" fill="rgba(6,42,58,0.85)" stroke={C.gray} strokeWidth="4" />
            <text x="175" y="338" textAnchor="middle" fill={cuOn > 0.5 ? "#9db0b8" : C.red} fontSize="36" fontWeight="900" fontFamily={FONT}>Fe</text>
            <rect x="382" y="286" width="126" height="82" rx="18" fill="rgba(6,42,58,0.85)" stroke={cuOn > 0.2 ? C.blue : C.gray} strokeWidth="4" />
            <text x="445" y="338" textAnchor="middle" fill={cuOn > 0.2 ? C.blue : "#9db0b8"} fontSize="36" fontWeight="900" fontFamily={FONT}>Cu</text>
          </g>
          {cuOn > 0 && <circle cx="445" cy="327" r={70 + 8 * Math.sin(f / 7)} fill="none" stroke={C.blue} strokeWidth="5" opacity={0.65 * cuOn} />}
        </svg>
        <div style={{ display: "flex", gap: 26, marginTop: -4 }}>
          <div style={pop(f, fps, cues.sc09_cold_low_o2, 0, { y: 26, from: 0.72 })}>
            <Pill size={44} border={C.coral} bg="rgba(6,42,58,0.9)">寒冷</Pill>
          </div>
          <div style={pop(f, fps, cues.sc09_cold_low_o2, 6, { y: 26, from: 0.72 })}>
            <Pill size={44} border={C.tealSoft} bg="rgba(6,42,58,0.9)">缺氧</Pill>
          </div>
        </div>
      </div>
      <div style={{ position: "absolute", right: 84, top: 178, width: 880 }}>
        <div style={{ borderRadius: 34, overflow: "hidden", border: `5px solid rgba(127,232,224,0.55)`, boxShadow: "0 24px 60px rgba(0,0,0,0.45)", transform: `scale(${1 + 0.015 * Math.sin(f / 24)})` }}>
          <Img src={staticFile(images.crab)} style={{ width: "100%", height: 520, objectFit: "cover", display: "block" }} />
        </div>
        <div style={{ ...pop(f, fps, cues.sc09_blue_better, 0, { y: 34, from: 0.78 }), display: "flex", justifyContent: "center", marginTop: 34 }}>
          <Pill size={62} border={C.blue} bg="rgba(6,42,58,0.92)" icon={<Drop size={44} color={C.blue} glow />}>
            血蓝蛋白反而更管用
          </Pill>
        </div>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-10 · conditions differ
// ---------------------------------------------------------------------------

const Sc10: React.FC<LocalProps> = ({ f, fps, cues, start }) => {
  const cards = [
    { title: "温暖 · 氧气足", tool: "铁工具高效", color: C.red, tag: "Fe", icon: <Drop size={92} color={C.red} glow /> },
    { title: "寒冷 · 缺氧", tool: "铜蓝工具更管用", color: C.blue, tag: "Cu", icon: <Drop size={92} color={C.blue} glow /> },
  ];
  return (
    <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
      <Scrim kind="full" />
      <div style={{ display: "flex", gap: 56, marginTop: -40 }}>
        {cards.map((c, i) => (
          <div key={c.title} style={{ width: 720, height: 520, borderRadius: 36, background: "rgba(6,42,58,0.8)", border: `6px solid ${c.color}`, boxShadow: `0 0 40px ${c.color}33`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 18, ...popAt(f, fps, start + 0.02 + i * 0.06, 0, { y: 0, from: 0.94 }) }}>
            <div style={{ opacity: prog(f, fps, cues.sc10_not_stronger ?? 73.57, 0.5) }}>{c.icon}</div>
            <div style={{ ...pop(f, fps, cues.sc10_not_stronger, i * 5, { y: 30, from: 0.84 }), fontFamily: FONT, fontWeight: 900, fontSize: 64, color: c.color }}>{c.title}</div>
            <div style={{ ...pop(f, fps, cues.sc10_not_stronger, 4 + i * 5, { y: 26, from: 0.86 }), fontFamily: FONT, fontWeight: 800, fontSize: 48, color: C.cream }}>{c.tool}</div>
          </div>
        ))}
      </div>
      <div style={{ position: "absolute", bottom: 96, left: 0, right: 0, display: "flex", flexDirection: "column", alignItems: "center", gap: 6 }}>
        <div style={{ ...pop(f, fps, cues.sc10_not_stronger, 8, { y: 26, from: 0.86 }), fontFamily: FONT, fontWeight: 700, fontSize: 46, color: C.tealSoft }}>
          不是谁更厉害
        </div>
        <div style={{ ...pop(f, fps, cues.sc10_conditions, 0, { y: 44, from: 0.72 }), fontFamily: FONT, fontWeight: 900, fontSize: 116, color: C.cream, letterSpacing: 10, textShadow: "0 12px 34px rgba(0,0,0,0.4)" }}>
          而是 <span style={{ color: C.gold }}>条件不同</span>
        </div>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-11 · evolution tree: inherited tools
// ---------------------------------------------------------------------------

const TreePaths: React.FC<{ p: number; stroke?: string }> = ({ p, stroke = "#8a7a5a" }) => {
  const paths = [
    "M 450 600 L 450 440",
    "M 450 440 C 430 372 350 352 262 312",
    "M 350 352 C 330 292 286 250 226 212",
    "M 300 332 C 268 342 232 342 194 322",
    "M 450 440 C 500 362 596 334 694 304",
    "M 596 334 C 638 266 690 232 760 204",
    "M 640 322 C 682 342 730 362 790 344",
  ];
  return (
    <g fill="none" stroke={stroke} strokeWidth="18" strokeLinecap="round" strokeLinejoin="round">
      {paths.map((d, i) => (
        <path key={i} d={d} pathLength={1} strokeDasharray={1} strokeDashoffset={1 - clamp01(p * 1.08 - i * 0.045)} />
      ))}
    </g>
  );
};

const Sc11: React.FC<LocalProps> = ({ f, fps, cues, start }) => {
  const grow = interpolate(f, [Math.round(start * fps), Math.round((start + 5.1) * fps)], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const envOn = prog(f, fps, cues.sc11_environment ?? 86.43, 0.7);
  const nodes = [
    { x: 226, y: 172, color: C.blue, label: "Cu" },
    { x: 760, y: 164, color: C.red, label: "Fe" },
    { x: 790, y: 384, color: C.blue, label: "Cu" },
  ];
  return (
    <AbsoluteFill>
      <Scrim kind="full" />
      <div style={{ position: "absolute", left: 120, top: 70, ...pop(f, fps, cues.sc11_ancestor, 0, { y: 30, from: 0.86 }), fontFamily: FONT, fontWeight: 900, fontSize: 84, color: C.cream, letterSpacing: 3 }}>
        祖先传下来的工具
      </div>
      <div style={{ position: "absolute", right: 120, top: 86, ...pop(f, fps, cues.sc11_environment, 0, { y: 30, from: 0.82 }), fontFamily: FONT, fontWeight: 900, fontSize: 72, color: C.tealSoft }}>
        环境挑选
      </div>
      <svg width="1100" height="760" viewBox="0 0 900 640" style={{ position: "absolute", left: 410, top: 250 }}>
        <TreePaths p={grow} stroke={envOn > 0 ? "#a89068" : "#8a7a5a"} />
        {nodes.map((n, i) => (
          <g key={i} opacity={clamp01((grow - 0.55) / 0.25)}>
            {envOn > 0 && <circle cx={n.x} cy={n.y} r={50 + 6 * Math.sin(f / 8 + i)} fill="none" stroke={C.teal} strokeWidth="5" opacity={0.75 * envOn} />}
          </g>
        ))}
      </svg>
      {nodes.map((n, i) => (
        <div
          key={i}
          style={{
            position: "absolute",
            left: 410 + (n.x / 900) * 1100 - 46,
            top: 250 + (n.y / 640) * 760 - 46,
            width: 92,
            height: 92,
            borderRadius: "50%",
            background: "rgba(6,42,58,0.94)",
            border: `6px solid ${n.color}`,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontFamily: NUMFONT,
            fontWeight: 900,
            fontSize: 42,
            color: n.color,
            boxShadow: `0 0 26px ${n.color}55`,
            ...pop(f, fps, cues.sc11_ancestor, i * 4, { y: 24, from: 0.6 }),
          }}
        >
          {n.label}
        </div>
      ))}
      <div style={{ position: "absolute", left: 130, bottom: 100, ...pop(f, fps, cues.sc11_ancestor, 8, { y: 30, from: 0.84 }), fontFamily: FONT, fontWeight: 700, fontSize: 46, color: C.cream, opacity: 0.92 }}>
        红、蓝工具都从祖先继承下来
      </div>
      <div style={{ position: "absolute", left: 130, bottom: 160, ...pop(f, fps, cues.sc11_environment, 8, { y: 30, from: 0.84 }), fontFamily: FONT, fontWeight: 700, fontSize: 44, color: C.tealSoft }}>
        血蓝蛋白在不同分支各自出现
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-12 · inherited toolboxes: Cu vs Fe
// ---------------------------------------------------------------------------

const Sc12: React.FC<LocalProps> = ({ f, fps, cues, images }) => (
  <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
    <Scrim kind="full" />
    <div style={{ display: "flex", gap: 60 }}>
      <div style={{ width: 760, height: 640, borderRadius: 38, background: "rgba(6,42,58,0.82)", border: `6px solid ${C.blue}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 12 }}>
        <div style={{ ...pop(f, fps, cues.sc12_octopus, 0, { y: 30, from: 0.6 }), display: "flex", alignItems: "center", gap: 14 }}>
          <Img src={staticFile(images.octopus)} style={{ width: 270, height: 164, objectFit: "cover", borderRadius: 22, border: `4px solid ${C.blue}` }} />
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 62, color: C.cream }}>章鱼</div>
        </div>
        <div style={{ ...pop(f, fps, cues.sc12_cu_tools, 0, { y: 34, from: 0.72 }), display: "flex", flexDirection: "column", alignItems: "center", gap: 8 }}>
          <div style={{ width: 150, height: 150, borderRadius: "50%", border: `8px solid ${C.blue}`, background: "rgba(74,168,255,0.18)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 76, color: C.blue }}>Cu</div>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 76, color: C.blue }}>铜工具</div>
          <div style={{ fontFamily: FONT, fontWeight: 800, fontSize: 44, color: C.cream }}>→ 章鱼 · 鲎 · 虾蟹</div>
        </div>
      </div>
      <div style={{ width: 760, height: 640, borderRadius: 38, background: "rgba(6,42,58,0.82)", border: `6px solid ${C.red}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 12 }}>
        <div style={{ ...pop(f, fps, cues.sc12_fe_tools, 0, { y: 34, from: 0.72 }), display: "flex", flexDirection: "column", alignItems: "center", gap: 8 }}>
          <div style={{ width: 150, height: 150, borderRadius: "50%", border: `8px solid ${C.red}`, background: "rgba(255,90,90,0.18)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 76, color: C.red }}>Fe</div>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 76, color: C.red }}>铁工具</div>
          <div style={{ fontFamily: FONT, fontWeight: 800, fontSize: 44, color: C.cream }}>→ 人类 · 好多动物</div>
        </div>
        <div style={{ ...pop(f, fps, cues.sc12_fe_tools, 5, { y: 28, from: 0.82 }), display: "flex", gap: 26, alignItems: "center", marginTop: 16 }}>
          <Drop size={76} color={C.red} glow />
          <FishIcon size={110} />
          <BirdIcon size={100} />
          <MammalIcon size={100} />
        </div>
      </div>
    </div>
  </AbsoluteFill>
);

// ---------------------------------------------------------------------------
// sc-13 · Antarctic icefish hero
// ---------------------------------------------------------------------------

const Sc13: React.FC<LocalProps> = ({ f, fps, cues, images, start, end }) => {
  const p = prog(f, fps, start, end - start);
  return (
    <AbsoluteFill>
      <Photo src={images.icefish} scale={1.04 + 0.05 * p} tx={-18 + 36 * p} />
      <Scrim kind="top" />
      <div style={{ position: "absolute", left: 110, top: 100 }}>
        <div style={pop(f, fps, cues.sc13_icefish, 0, { y: 40, from: 0.86 })}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 118, color: C.cream, textShadow: "0 10px 34px rgba(0,0,0,0.5)" }}>南极冰鱼</div>
          <div style={{ fontFamily: FONT, fontWeight: 700, fontSize: 44, color: C.tealSoft, marginTop: 12 }}>南极 · 寒冷 · 富氧</div>
        </div>
      </div>
      <div style={{ position: "absolute", left: 110, bottom: 120, ...pop(f, fps, cues.sc13_colorless, 0, { y: 36, from: 0.78 }), display: "flex", alignItems: "center", gap: 24 }}>
        <Drop size={104} pale />
        <Pill size={58} border={C.tealSoft} bg="rgba(6,42,58,0.9)" color={C.cream}>
          血几乎无色 · 成体丢了血红蛋白
        </Pill>
      </div>
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div
          key={i}
          style={{
            position: "absolute",
            left: 200 + random(`ice-x-${i}`) * 1500,
            top: (((random(`ice-y-${i}`) * 900 - f * (0.6 + random(`ice-v-${i}`) * 0.9)) % 1040) + 1040) % 1040 - 40,
            width: 14 + random(`ice-s-${i}`) * 26,
            height: 14 + random(`ice-s-${i}`) * 26,
            transform: "rotate(45deg)",
            borderRadius: 4,
            background: "rgba(214,240,246,0.4)",
            boxShadow: "0 0 14px rgba(214,240,246,0.35)",
          }}
        />
      ))}
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-14 · icefish compensation: volume / heart / vessels
// ---------------------------------------------------------------------------

const Sc14: React.FC<LocalProps> = ({ f, fps, cues, start }) => {
  const items = [
    { cue: cues.sc14_blood_volume, title: "更大的血容量", color: C.blue, icon: <Drop size={170} color={C.blue} glow /> },
    { cue: cues.sc14_heart, title: "心脏泵血", color: C.coral, icon: <HeartIcon size={178} color={C.coral} style={{ filter: `drop-shadow(0 0 22px ${C.coral})` }} /> },
    { cue: cues.sc14_vessels, title: "更粗的血管", color: C.teal, icon: <VesselIcon size={190} /> },
  ];
  return (
    <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
      <Scrim kind="full" />
      <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 72, color: C.cream, letterSpacing: 4, marginBottom: 44, ...popAt(f, fps, start + 0.05, 0, { y: 24, from: 0.9 }) }}>
        冰鱼的<span style={{ color: C.tealSoft }}>补偿</span>办法
      </div>
      <div style={{ display: "flex", gap: 50 }}>
        {items.map((it, i) => (
          <div key={it.title} style={{ width: 520, height: 480, borderRadius: 36, background: "rgba(6,42,58,0.82)", border: `5px solid ${it.color}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 22, ...popAt(f, fps, start + 0.05 + i * 0.06, 0, { y: 0, from: 0.94 }) }}>
            <div style={{ ...pop(f, fps, it.cue, 0, { y: 32, from: 0.6 }), height: 210, display: "flex", alignItems: "center", justifyContent: "center" }}>{it.icon}</div>
            <div style={{ ...pop(f, fps, it.cue, 4, { y: 28, from: 0.82 }), fontFamily: FONT, fontWeight: 900, fontSize: 60, color: C.cream, textAlign: "center" }}>{it.title}</div>
          </div>
        ))}
      </div>
      <svg width="1500" height="70" viewBox="0 0 1500 70" style={{ marginTop: 26 }}>
        <line x1="40" y1="35" x2="1460" y2="35" stroke="rgba(127,232,224,0.28)" strokeWidth="6" strokeLinecap="round" />
        {[0, 1, 2, 3, 4, 5].map((i) => {
          const x = 60 + (((f * 2.2 + i * 250) % 1400) + 1400) % 1400;
          return <circle key={i} cx={x} cy="35" r="11" fill={C.tealSoft} opacity={0.8} />;
        })}
      </svg>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-15 · adaptation or accident: balance scale
// ---------------------------------------------------------------------------

const Sc15: React.FC<LocalProps> = ({ f, fps, cues }) => {
  const tilt = Math.sin(f / 22) * 5;
  return (
    <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
      <Scrim kind="full" />
      <div style={{ position: "relative", width: 1200, height: 640 }}>
        <svg width="1200" height="640" viewBox="0 0 1200 640" style={{ position: "absolute", inset: 0 }}>
          <rect x="582" y="180" width="36" height="360" rx="16" fill={C.tealSoft} opacity="0.75" />
          <rect x="440" y="530" width="320" height="38" rx="19" fill={C.tealSoft} opacity="0.6" />
          <g transform={`rotate(${tilt} 600 190)`}>
            <rect x="200" y="176" width="800" height="26" rx="13" fill={C.cream} opacity="0.92" />
            <line x1="240" y1="200" x2="240" y2="330" stroke={C.cream} strokeWidth="6" opacity="0.7" />
            <line x1="960" y1="200" x2="960" y2="330" stroke={C.cream} strokeWidth="6" opacity="0.7" />
            <ellipse cx="240" cy="342" rx="150" ry="22" fill="rgba(6,42,58,0.9)" stroke={C.cream} strokeWidth="5" />
            <ellipse cx="960" cy="342" rx="150" ry="22" fill="rgba(6,42,58,0.9)" stroke={C.cream} strokeWidth="5" />
          </g>
          <circle cx="600" cy="190" r="24" fill={C.gold} />
        </svg>
        <div style={{ position: "absolute", left: 88, top: 198, width: 310, textAlign: "center", ...pop(f, fps, cues.sc15_adaptation, 0, { y: 26, from: 0.72 }) }}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 84, color: C.tealSoft }}>适应？</div>
        </div>
        <div style={{ position: "absolute", right: 88, top: 198, width: 310, textAlign: "center", ...pop(f, fps, cues.sc15_adaptation, 7, { y: 26, from: 0.72 }) }}>
          <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 84, color: C.coral }}>偶然？</div>
        </div>
        <div style={{ position: "absolute", left: 0, right: 0, top: 392, display: "flex", justifyContent: "center", ...pop(f, fps, cues.sc15_debate, 0, { y: 40, from: 0.7 }) }}>
          <div style={{ transform: "rotate(-5deg)", border: `8px solid ${C.coral}`, borderRadius: 24, padding: "24px 46px", background: "rgba(6,42,58,0.92)", fontFamily: FONT, fontWeight: 900, fontSize: 80, color: C.coral, letterSpacing: 4, boxShadow: `0 0 40px ${C.coral}44` }}>
            科学家还在讨论
          </div>
        </div>
        <div style={{ position: "absolute", left: 0, right: 0, top: 560, textAlign: "center", ...pop(f, fps, cues.sc15_debate, 8, { y: 22, from: 0.85 }), fontFamily: FONT, fontWeight: 700, fontSize: 42, color: C.cream, opacity: 0.9 }}>
          不是定论
        </div>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-16 · tree vs ladder
// ---------------------------------------------------------------------------

const Sc16: React.FC<LocalProps> = ({ f, fps, cues, start }) => {
  const grow = interpolate(f, [Math.round(start * fps), Math.round((start + 5.3) * fps)], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const strike = prog(f, fps, cues.sc16_evolution ?? 133.78, 0.35);
  const treeOn = prog(f, fps, cues.sc16_tree ?? 135.24, 0.6);
  return (
    <AbsoluteFill>
      <Scrim kind="full" />
      <div style={{ position: "absolute", left: 120, top: 150, width: 520, height: 690, borderRadius: 34, background: "rgba(6,42,58,0.72)", border: "4px solid rgba(255,248,236,0.25)" }}>
        <div style={{ position: "absolute", left: 0, right: 0, top: 26, textAlign: "center", fontFamily: FONT, fontWeight: 800, fontSize: 44, color: "rgba(255,248,236,0.75)" }}>阶梯？</div>
        <svg width="520" height="600" viewBox="0 0 520 600" style={{ position: "absolute", top: 100 }}>
          {[0, 1, 2, 3, 4].map((i) => (
            <React.Fragment key={i}>
              <rect x={140 + i * 44} y={480 - i * 88} width={170 - i * 14} height={20} rx="8" fill={i === 4 ? C.coral : "rgba(255,248,236,0.75)"} />
              <rect x={270 + i * 44} y={360 - i * 88} width={20} height={120} fill="rgba(255,248,236,0.5)" />
            </React.Fragment>
          ))}
          <g opacity={strike}>
            <path d="M90 470 L430 120" stroke={C.coral} strokeWidth="22" strokeLinecap="round" />
            <path d="M430 470 L90 120" stroke={C.coral} strokeWidth="22" strokeLinecap="round" />
          </g>
        </svg>
      </div>
      <div style={{ position: "absolute", right: 100, top: 120, width: 1080, height: 720 }}>
        <svg width="1080" height="760" viewBox="0 0 900 640" style={{ position: "absolute", left: 0, top: 0 }}>
          <TreePaths p={grow} stroke={treeOn > 0 ? "#b09a70" : "#8a7a5a"} />
          {treeOn > 0 && (
            <>
              <circle cx="226" cy="212" r={44 + 5 * Math.sin(f / 8)} fill="none" stroke={C.blue} strokeWidth="5" opacity={0.75 * treeOn} />
              <circle cx="760" cy="204" r={44 + 5 * Math.sin(f / 8 + 2)} fill="none" stroke={C.red} strokeWidth="5" opacity={0.75 * treeOn} />
              <circle cx="790" cy="344" r={44 + 5 * Math.sin(f / 8 + 4)} fill="none" stroke={C.blue} strokeWidth="5" opacity={0.75 * treeOn} />
            </>
          )}
        </svg>
      </div>
      <div style={{ position: "absolute", left: 0, right: 0, top: 24, display: "flex", justifyContent: "center", ...pop(f, fps, cues.sc16_evolution, 0, { y: 34, from: 0.82 }) }}>
        <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 92, color: C.cream, textShadow: "0 10px 30px rgba(0,0,0,0.45)" }}>
          进化不是<span style={{ color: C.coral }}>排行榜</span>
        </div>
      </div>
      {[
        { x: 226, y: 212, color: C.blue, label: "Cu" },
        { x: 760, y: 204, color: C.red, label: "Fe" },
        { x: 790, y: 344, color: C.blue, label: "Cu" },
      ].map((n, i) => (
        <div
          key={i}
          style={{
            position: "absolute",
            left: 740 + n.x * 1.2 - 40,
            top: 120 + n.y * 1.2 - 40,
            width: 80,
            height: 80,
            borderRadius: "50%",
            background: "rgba(6,42,58,0.94)",
            border: `5px solid ${n.color}`,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontFamily: NUMFONT,
            fontWeight: 900,
            fontSize: 36,
            color: n.color,
            boxShadow: `0 0 22px ${n.color}55`,
            ...pop(f, fps, cues.sc16_tree, i * 4, { y: 20, from: 0.6 }),
          }}
        >
          {n.label}
        </div>
      ))}
      <div style={{ position: "absolute", left: 760, bottom: 90, ...pop(f, fps, cues.sc16_tree, 0, { y: 32, from: 0.82 }) }}>
        <Pill size={58} border={C.teal} bg="rgba(6,42,58,0.92)">更像一棵大树 · 各支都有出路</Pill>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-17 · two badges, own environments
// ---------------------------------------------------------------------------

const Sc17: React.FC<LocalProps> = ({ f, fps, cues, start }) => (
  <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
    <Scrim kind="full" />
    <div style={{ display: "flex", gap: 70 }}>
      {[
        { title: "温暖 · 氧气足", color: C.red, cue: cues.sc17_environment, icon: <Drop size={120} color={C.red} glow /> },
        { title: "寒冷 · 缺氧", color: C.blue, cue: cues.sc17_environment, icon: <HorseshoeCrab size={250} /> },
      ].map((b, i) => (
        <div key={b.title} style={{ width: 620, height: 560, borderRadius: 44, background: "rgba(6,42,58,0.8)", border: `6px solid ${b.color}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 20, boxShadow: `0 0 50px ${b.color}33`, ...popAt(f, fps, start + 0.05 + i * 0.08, 0, { y: 0, from: 0.94 }) }}>
          <div style={{ ...pop(f, fps, b.cue, i * 5, { y: 30, from: 0.7 }), height: 250, display: "flex", alignItems: "center", justifyContent: "center" }}>{b.icon}</div>
          <div style={{ ...pop(f, fps, b.cue, 3 + i * 5, { y: 26, from: 0.84 }), fontFamily: FONT, fontWeight: 900, fontSize: 62, color: b.color }}>{b.title}</div>
          <div style={{ ...pop(f, fps, b.cue, 6 + i * 5, { y: 22, from: 0.86 }), fontFamily: FONT, fontWeight: 700, fontSize: 40, color: C.cream }}>
            {i === 0 ? "红了很久的老办法" : "蓝血在这里很合适"}
          </div>
        </div>
      ))}
    </div>
    <div style={{ position: "absolute", bottom: 70, left: 0, right: 0, display: "flex", justifyContent: "center", ...pop(f, fps, cues.sc17_no_branch_higher, 0, { y: 36, from: 0.8 }) }}>
      <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 82, color: C.cream, letterSpacing: 3, textShadow: "0 10px 30px rgba(0,0,0,0.45)" }}>
        没有哪条分支<span style={{ color: C.gold }}>天生更高级</span>
      </div>
    </div>
  </AbsoluteFill>
);

// ---------------------------------------------------------------------------
// sc-18 · recap cards: red = iron, blue = copper
// ---------------------------------------------------------------------------

const Sc18: React.FC<LocalProps> = ({ f, fps, cues, start }) => (
  <AbsoluteFill style={{ alignItems: "center", justifyContent: "center" }}>
    <Scrim kind="full" />
    <div style={{ display: "flex", gap: 70 }}>
      {[
        { title: "红血常用铁", tag: "Fe", color: C.red, cue: cues.sc18_red_iron },
        { title: "蓝血常用铜", tag: "Cu", color: C.blue, cue: cues.sc18_blue_copper },
      ].map((c, i) => (
        <div key={c.title} style={{ width: 720, height: 540, borderRadius: 40, background: "rgba(6,42,58,0.82)", border: `6px solid ${c.color}`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 18, ...popAt(f, fps, start + 0.05 + i * 0.08, 0, { y: 0, from: 0.94 }) }}>
          <div style={{ ...pop(f, fps, c.cue, 0, { y: 32, from: 0.6 }), display: "flex", alignItems: "center", gap: 20 }}>
            <Drop size={120} color={c.color} glow />
            <div style={{ width: 140, height: 140, borderRadius: "50%", border: `7px solid ${c.color}`, background: "rgba(6,42,58,0.9)", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: NUMFONT, fontWeight: 900, fontSize: 68, color: c.color }}>{c.tag}</div>
          </div>
          <div style={{ ...pop(f, fps, c.cue, 4, { y: 30, from: 0.82 }), fontFamily: FONT, fontWeight: 900, fontSize: 86, color: c.color }}>{c.title}</div>
          <div style={{ ...pop(f, fps, c.cue, 8, { y: 24, from: 0.86 }), fontFamily: FONT, fontWeight: 700, fontSize: 42, color: C.cream }}>
            {i === 0 ? "血红蛋白 · 搬运氧气" : "血蓝蛋白 · 遇氧变蓝"}
          </div>
        </div>
      ))}
    </div>
  </AbsoluteFill>
);

// ---------------------------------------------------------------------------
// sc-19 · two blue-blood characters meet: another solution
// ---------------------------------------------------------------------------

const Sc19: React.FC<LocalProps> = ({ f, fps, cues, images, start, end }) => {
  const p = prog(f, fps, start, end - start);
  return (
    <AbsoluteFill>
      <Scrim kind="full" />
      <div style={{ position: "absolute", left: 130 + 30 * p, top: 290, width: 640, height: 400, borderRadius: 36, overflow: "hidden", border: `5px solid ${C.teal}`, boxShadow: "0 22px 54px rgba(0,0,0,0.4)" }}>
        <Img src={staticFile(images.octopus)} style={{ width: "100%", height: "100%", objectFit: "cover" }} />
      </div>
      <div style={{ position: "absolute", right: 130 - 30 * p, top: 230 }}>
        <HorseshoeCrab size={660} />
      </div>
      {[0, 1, 2, 3, 4].map((i) => (
        <div key={i} style={{ position: "absolute", left: 420 + i * 220 + Math.sin(f / 18 + i) * 30, top: 200 + ((f * (1.2 + i * 0.2) + i * 90) % 500), width: 34, height: 34, borderRadius: "50%", background: "rgba(74,168,255,0.45)", boxShadow: `0 0 22px ${C.blue}`, opacity: 0.8 }} />
      ))}
      <div style={{ position: "absolute", left: 0, right: 0, top: 70, display: "flex", justifyContent: "center", ...pop(f, fps, cues.sc19_not_lower, 0, { y: 36, from: 0.76 }) }}>
        <div style={{ fontFamily: FONT, fontWeight: 900, fontSize: 100, color: C.cream, letterSpacing: 6, textShadow: "0 10px 34px rgba(0,0,0,0.5)" }}>
          蓝血 <span style={{ color: C.coral }}>≠</span> 低等
        </div>
      </div>
      <div style={{ position: "absolute", left: 0, right: 0, bottom: 66, display: "flex", justifyContent: "center", ...pop(f, fps, cues.sc19_alternative, 0, { y: 40, from: 0.74 }) }}>
        <Pill size={74} border={C.blue} bg="rgba(6,42,58,0.94)" icon={<Drop size={54} color={C.blue} glow />}>
          另一种方案
        </Pill>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// sc-20 · interactive end card
// ---------------------------------------------------------------------------

const Sc20: React.FC<LocalProps> = ({ f, fps, cues, images }) => {
  const pulse = 1 + 0.03 * Math.sin(f / 8);
  return (
    <AbsoluteFill style={{ fontFamily: FONT }}>
      <Photo src={images.both} scale={1.08} opacity={0.22} />
      <AbsoluteFill style={{ background: "radial-gradient(1100px 720px at 50% 45%, rgba(6,42,58,0.78) 0%, rgba(3,27,40,0.92) 100%)" }} />
      <div style={{ position: "absolute", inset: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 42 }}>
        <div style={{ ...pop(f, fps, cues.sc20_ask, 0, { y: 48, from: 0.8 }), textAlign: "center" }}>
          <div style={{ fontSize: 64, fontWeight: 800, color: C.tealSoft, letterSpacing: 4, marginBottom: 10 }}>下一个动物秘密</div>
          <div style={{ fontSize: 122, fontWeight: 900, color: C.cream, letterSpacing: 4, textShadow: "0 12px 36px rgba(0,0,0,0.4)" }}>
            你来<span style={{ color: C.gold }}>点题</span>
          </div>
        </div>
        <div style={{ display: "flex", gap: 26, alignItems: "center", flexWrap: "wrap", justifyContent: "center", maxWidth: 1640 }}>
          <div style={pop(f, fps, cues.sc20_comment, 0, { y: 36, from: 0.72 })}>
            <Pill size={58} border={C.teal} bg="rgba(6,42,58,0.9)">评论区告诉我们</Pill>
          </div>
          <div style={pop(f, fps, cues.sc20_save, 0, { y: 36, from: 0.72 })}>
            <Pill size={58} border={C.gold} bg="rgba(6,42,58,0.9)" icon={<Star size={48} color={C.gold} style={{ transform: `scale(${pulse})` }} />}>收藏</Pill>
          </div>
          <div style={pop(f, fps, cues.sc20_share, 0, { y: 36, from: 0.72 })}>
            <Pill size={58} border={C.coral} bg="rgba(6,42,58,0.9)">转发</Pill>
          </div>
          <div style={pop(f, fps, cues.sc20_follow, 0, { y: 36, from: 0.72 })}>
            <Pill size={58} border={C.blue} bg="rgba(6,42,58,0.9)">关注</Pill>
          </div>
        </div>
      </div>
      <div style={{ position: "absolute", left: 90, bottom: 58, display: "flex", gap: 18, alignItems: "center", opacity: 0.85 }}>
        <Drop size={42} color={C.red} />
        <span style={{ fontFamily: FONT, fontWeight: 800, fontSize: 32, color: C.cream }}>铁</span>
        <span style={{ fontFamily: FONT, fontWeight: 800, fontSize: 32, color: C.gray }}>|</span>
        <Drop size={42} color={C.blue} />
        <span style={{ fontFamily: FONT, fontWeight: 800, fontSize: 32, color: C.cream }}>铜</span>
      </div>
    </AbsoluteFill>
  );
};

// ---------------------------------------------------------------------------
// root composition
// ---------------------------------------------------------------------------

const SCENES: Array<{ id: string; Comp: React.FC<LocalProps> }> = [
  { id: "sc-01", Comp: Sc01 },
  { id: "sc-02", Comp: Sc02 },
  { id: "sc-03", Comp: Sc03 },
  { id: "sc-04", Comp: Sc04 },
  { id: "sc-05", Comp: Sc05 },
  { id: "sc-06", Comp: Sc06 },
  { id: "sc-07", Comp: Sc07 },
  { id: "sc-08", Comp: Sc08 },
  { id: "sc-09", Comp: Sc09 },
  { id: "sc-10", Comp: Sc10 },
  { id: "sc-11", Comp: Sc11 },
  { id: "sc-12", Comp: Sc12 },
  { id: "sc-13", Comp: Sc13 },
  { id: "sc-14", Comp: Sc14 },
  { id: "sc-15", Comp: Sc15 },
  { id: "sc-16", Comp: Sc16 },
  { id: "sc-17", Comp: Sc17 },
  { id: "sc-18", Comp: Sc18 },
  { id: "sc-19", Comp: Sc19 },
  { id: "sc-20", Comp: Sc20 },
];

export const Scene: React.FC<SceneProps> = (props) => {
  const f = useCurrentFrame();
  const { fps } = useVideoConfig();
  const cues = props.cues || {};
  const images = props.images || {};
  const marks: Record<string, SceneMark> = { ...FALLBACK };
  for (const s of props.scenes || []) marks[s.id] = s;

  return (
    <AbsoluteFill style={{ background: C.bg, fontFamily: FONT }}>
      <SeaStage f={f} fps={fps} />
      {SCENES.map(({ id, Comp }) => {
        const m = marks[id];
        if (!m) return null;
        const sF = m.start_seconds * fps;
        const eF = m.end_seconds * fps;
        if (f < sF - 2 || f > eF + 2) return null;
        const fadeIn = interpolate(f, [sF, sF + 0.3 * fps], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
        const fadeOut = interpolate(f, [eF - 0.3 * fps, eF], [1, 0], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
        const opacity = Math.min(fadeIn, fadeOut);
        return (
          <AbsoluteFill key={id} style={{ opacity }}>
            <Comp f={f} fps={fps} cues={cues} images={images} start={m.start_seconds} end={m.end_seconds} />
          </AbsoluteFill>
        );
      })}
    </AbsoluteFill>
  );
};

export const calculateMetadata: CalculateMetadataFunction<SceneProps> = async ({ props }) => {
  const fps = props.fps || 30;
  const durationSeconds = props.durationSeconds || 174.2;
  return {
    durationInFrames: Math.round(durationSeconds * fps),
    fps,
    width: props.width || 1920,
    height: props.height || 1080,
  };
};