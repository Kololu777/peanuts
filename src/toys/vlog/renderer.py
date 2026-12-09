"""Standalone HTML Vlog player renderer with dopamine effects, variable time-warp, and Web Audio SE."""

from __future__ import annotations

import html

from toys.vlog.models import VlogTimeline
from toys.vlog.sanitize import json_for_html_script

_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__PAGE_TITLE__</title>
<style>
  :root {
    --bg: #070812;
    --panel: rgba(15, 18, 36, 0.88);
    --panel-border: rgba(120, 140, 255, 0.24);
    --text: #eef2ff;
    --muted: #8b95c9;
    --cyan: #00f0ff;
    --magenta: #ff2bd6;
    --gold: #ffd43b;
    --green: #22f58e;
    --red: #ff3b5c;
    --purple: #9b5cff;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --sans: system-ui, -apple-system, "Segoe UI", "Hiragino Sans", "Noto Sans JP", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    height: 100%;
    background: radial-gradient(circle at 18% 12%, #15193a 0%, var(--bg) 55%, #05050b 100%);
    color: var(--text);
    font-family: var(--sans);
    overflow: hidden;
  }
  body.shake {
    animation: screenShake 0.42s cubic-bezier(.36,.07,.19,.97) both;
  }
  @keyframes screenShake {
    10%, 90% { transform: translate3d(-4px, 2px, 0); }
    20%, 80% { transform: translate3d(6px, -3px, 0); }
    30%, 50%, 70% { transform: translate3d(-8px, 4px, 0); }
    40%, 60% { transform: translate3d(8px, -4px, 0); }
  }

  #fx-canvas {
    position: fixed;
    inset: 0;
    width: 100vw;
    height: 100vh;
    pointer-events: none;
    z-index: 60;
  }
  #vignette-flash {
    position: fixed;
    inset: 0;
    pointer-events: none;
    z-index: 55;
    opacity: 0;
    transition: opacity 0.25s ease-out;
  }
  #vignette-flash.red {
    background: radial-gradient(circle, transparent 45%, rgba(255, 59, 92, 0.65) 100%);
    opacity: 1;
  }
  #vignette-flash.gold {
    background: radial-gradient(circle, transparent 45%, rgba(255, 212, 59, 0.45) 100%);
    opacity: 1;
  }
  #vignette-flash.cyan {
    background: radial-gradient(circle, transparent 45%, rgba(0, 240, 255, 0.48) 100%);
    opacity: 1;
  }
  #vignette-flash.green {
    background: radial-gradient(circle, transparent 45%, rgba(34, 245, 142, 0.48) 100%);
    opacity: 1;
  }

  /* Cut-in Banner */
  #cutin {
    position: fixed;
    left: 0;
    right: 0;
    top: 34%;
    z-index: 70;
    pointer-events: none;
    display: flex;
    justify-content: center;
    align-items: center;
    opacity: 0;
    transform: translateX(-120%) skewX(-14deg) scale(0.95);
    transition: none;
  }
  #cutin.show {
    animation: cutinAnim 1.45s cubic-bezier(0.16, 1, 0.3, 1) forwards;
  }
  @keyframes cutinAnim {
    0%   { opacity: 0; transform: translateX(-110%) skewX(-14deg) scale(0.92); }
    14%  { opacity: 1; transform: translateX(0%) skewX(-14deg) scale(1.04); }
    24%  { opacity: 1; transform: translateX(0%) skewX(-14deg) scale(1.0); }
    80%  { opacity: 1; transform: translateX(2%) skewX(-14deg) scale(1.0); }
    100% { opacity: 0; transform: translateX(115%) skewX(-14deg) scale(1.05); }
  }
  .cutin-bar {
    width: 100%;
    padding: 18px 48px;
    border-top: 3px solid #fff;
    border-bottom: 3px solid #fff;
    box-shadow: 0 0 42px rgba(0, 0, 0, 0.85);
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 4px;
    backdrop-filter: blur(8px);
  }
  .cutin-bar.subagent {
    background: linear-gradient(90deg, rgba(0,240,255,0.12), rgba(0,240,255,0.88) 25%, rgba(255,43,214,0.9) 75%, rgba(255,43,214,0.12));
    border-color: var(--cyan);
    box-shadow: 0 0 50px rgba(0, 240, 255, 0.7);
  }
  .cutin-bar.skill {
    background: linear-gradient(90deg, rgba(155,92,255,0.14), rgba(255,212,59,0.92) 30%, rgba(155,92,255,0.92) 72%, rgba(155,92,255,0.14));
    border-color: var(--gold);
    box-shadow: 0 0 50px rgba(255, 212, 59, 0.7);
  }
  .cutin-bar.victory {
    background: linear-gradient(90deg, rgba(34,245,142,0.12), rgba(34,245,142,0.92) 35%, rgba(0,240,255,0.88) 70%, rgba(0,240,255,0.12));
    border-color: var(--green);
    box-shadow: 0 0 50px rgba(34, 245, 142, 0.75);
  }
  .cutin-bar.error {
    background: linear-gradient(90deg, rgba(255,59,92,0.12), rgba(255,59,92,0.92) 35%, rgba(255,120,40,0.9) 70%, rgba(255,59,92,0.12));
    border-color: var(--red);
    box-shadow: 0 0 50px rgba(255, 59, 92, 0.75);
  }
  .cutin-kicker {
    font-family: var(--mono);
    font-size: 13px;
    font-weight: 900;
    letter-spacing: 0.28em;
    color: #050712;
    background: rgba(255,255,255,0.9);
    padding: 2px 12px;
    border-radius: 999px;
  }
  .cutin-title {
    font-size: clamp(24px, 3.6vw, 46px);
    font-weight: 900;
    letter-spacing: 0.06em;
    color: #ffffff;
    text-shadow: 0 3px 0 rgba(0,0,0,0.55), 0 0 22px rgba(255,255,255,0.65);
    text-align: center;
  }
  .cutin-sub {
    font-family: var(--mono);
    font-size: 14px;
    font-weight: 700;
    color: #090c18;
    background: rgba(255,255,255,0.82);
    padding: 2px 10px;
    border-radius: 6px;
  }

  /* Main App Layout */
  .app {
    display: grid;
    grid-template-rows: 58px 1fr 116px;
    height: 100vh;
    gap: 10px;
    padding: 10px 14px;
    position: relative;
    z-index: 10;
  }

  /* Top Vlog HUD */
  .hud {
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: var(--panel);
    border: 1px solid var(--panel-border);
    border-radius: 12px;
    padding: 0 16px;
    gap: 12px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.35);
  }
  .hud-left {
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }
  .rec-pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-family: var(--mono);
    font-weight: 800;
    font-size: 12px;
    padding: 4px 10px;
    border-radius: 999px;
    background: rgba(255, 59, 92, 0.16);
    border: 1px solid rgba(255, 59, 92, 0.65);
    color: #ff6b84;
    flex-shrink: 0;
  }
  .rec-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--red);
    box-shadow: 0 0 10px var(--red);
    animation: blink 1.1s infinite;
  }
  .rec-pill.paused .rec-dot { animation: none; opacity: 0.35; }
  @keyframes blink { 0%, 49% { opacity: 1; } 50%, 100% { opacity: 0.2; } }
  .vlog-title {
    font-weight: 800;
    font-size: 15px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .provider-badge {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 800;
    padding: 3px 8px;
    border-radius: 6px;
    background: rgba(0, 240, 255, 0.14);
    border: 1px solid rgba(0, 240, 255, 0.45);
    color: var(--cyan);
    flex-shrink: 0;
  }
  .hud-right {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-shrink: 0;
  }
  .hud-metric {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    font-family: var(--mono);
  }
  .hud-metric .label {
    font-size: 10px;
    color: var(--muted);
    letter-spacing: 0.08em;
  }
  .hud-metric .val {
    font-size: 14px;
    font-weight: 800;
  }
  .speed-badge {
    font-family: var(--mono);
    font-weight: 900;
    font-size: 14px;
    padding: 5px 11px;
    border-radius: 8px;
    background: rgba(155, 92, 255, 0.2);
    border: 1px solid rgba(155, 92, 255, 0.65);
    color: #d7bcff;
    transition: all 0.2s;
  }
  .speed-badge.warp {
    background: rgba(255, 212, 59, 0.22);
    border-color: var(--gold);
    color: var(--gold);
    box-shadow: 0 0 18px rgba(255, 212, 59, 0.35);
  }
  .speed-badge.slow {
    background: rgba(0, 240, 255, 0.22);
    border-color: var(--cyan);
    color: var(--cyan);
    box-shadow: 0 0 18px rgba(0, 240, 255, 0.4);
  }
  .combo-box {
    font-family: var(--mono);
    font-weight: 900;
    font-size: 14px;
    padding: 5px 12px;
    border-radius: 8px;
    background: rgba(255, 43, 214, 0.14);
    border: 1px solid rgba(255, 43, 214, 0.55);
    color: #ff7ae8;
    min-width: 112px;
    text-align: center;
    transition: transform 0.14s ease;
  }
  .combo-box.pop { transform: scale(1.18); }
  .combo-box.fever {
    background: linear-gradient(135deg, rgba(255,43,214,0.45), rgba(255,212,59,0.45));
    border-color: var(--gold);
    color: #fff;
    box-shadow: 0 0 22px rgba(255, 43, 214, 0.6);
  }

  /* Center Workspace */
  .main-grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 350px;
    gap: 10px;
    min-height: 0;
  }
  @media (max-width: 960px) {
    .main-grid { grid-template-columns: 1fr; }
    .side-col { display: none; }
  }

  /* Left Stage */
  .stage {
    display: grid;
    grid-template-rows: auto 1fr auto;
    background: var(--panel);
    border: 1px solid var(--panel-border);
    border-radius: 14px;
    overflow: hidden;
    position: relative;
    min-height: 0;
  }
  .stage-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 10px 14px;
    background: rgba(9, 11, 24, 0.8);
    border-bottom: 1px solid rgba(120, 140, 255, 0.18);
    gap: 10px;
  }
  .stage-badges {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
    flex-wrap: wrap;
  }
  .pill {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 800;
    padding: 3px 8px;
    border-radius: 6px;
    letter-spacing: 0.04em;
    flex-shrink: 0;
  }
  .pill-actor { background: rgba(155, 92, 255, 0.22); border: 1px solid var(--purple); color: #e2ccff; }
  .pill-actor.sub { background: rgba(0, 240, 255, 0.2); border-color: var(--cyan); color: var(--cyan); }
  .pill-actor.user { background: rgba(255, 255, 255, 0.14); border-color: #cbd5ff; color: #fff; }
  .pill-kind { background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.2); color: #d6dcff; }
  .pill-kind.skill { background: rgba(255,212,59,0.22); border-color: var(--gold); color: var(--gold); }
  .pill-kind.subagent { background: rgba(0,240,255,0.22); border-color: var(--cyan); color: var(--cyan); }
  .pill-kind.test_pass { background: rgba(34,245,142,0.22); border-color: var(--green); color: var(--green); }
  .pill-kind.test_fail, .pill-kind.error { background: rgba(255,59,92,0.24); border-color: var(--red); color: #ff8599; }
  .pill-kind.edit { background: rgba(255,43,214,0.2); border-color: var(--magenta); color: #ff99ee; }
  .pill-kind.think { background: rgba(155,92,255,0.22); border-color: var(--purple); color: #d4b5ff; }
  .stage-title {
    font-family: var(--mono);
    font-size: 13px;
    font-weight: 700;
    color: #fff;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .stage-dur {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
    flex-shrink: 0;
  }

  .terminal-wrap {
    position: relative;
    padding: 16px 18px;
    overflow-y: auto;
    font-family: var(--mono);
    font-size: 13.5px;
    line-height: 1.62;
    background:
      linear-gradient(rgba(18, 22, 46, 0.28) 1px, transparent 1px),
      rgba(5, 7, 16, 0.72);
    background-size: 100% 24px;
  }
  .event-progress-bar {
    position: sticky;
    top: 0;
    height: 3px;
    background: rgba(255,255,255,0.08);
    border-radius: 99px;
    margin-bottom: 12px;
    overflow: hidden;
  }
  .event-progress-fill {
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, var(--cyan), var(--magenta), var(--gold));
    transition: width 0.08s linear;
  }
  .code-view {
    margin: 0;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .diff-add { color: #5efca9; background: rgba(34, 245, 142, 0.11); display: block; padding: 0 6px; border-left: 2px solid var(--green); }
  .diff-del { color: #ff7d95; background: rgba(255, 59, 92, 0.12); display: block; padding: 0 6px; border-left: 2px solid var(--red); }
  .diff-hdr { color: var(--cyan); font-weight: 700; display: block; padding: 2px 0; }
  .cursor-caret {
    display: inline-block;
    width: 8px;
    height: 15px;
    background: var(--cyan);
    vertical-align: middle;
    margin-left: 2px;
    animation: blink 0.75s infinite;
  }

  /* Vlog Subtitle Bar */
  .subtitle-bar {
    padding: 12px 18px;
    background: linear-gradient(180deg, rgba(10,12,28,0.85), rgba(6,8,18,0.98));
    border-top: 1px solid rgba(120, 140, 255, 0.24);
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .sub-tag {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 900;
    padding: 4px 8px;
    border-radius: 6px;
    background: var(--gold);
    color: #090b14;
    flex-shrink: 0;
  }
  .subtitle-text {
    font-size: clamp(15px, 1.55vw, 19px);
    font-weight: 900;
    color: #fff;
    text-shadow: 0 2px 0 #000, 0 0 14px rgba(0, 240, 255, 0.35);
    line-height: 1.35;
  }
  .subtitle-text.pop {
    animation: subPop 0.28s cubic-bezier(0.22, 1, 0.36, 1);
  }
  @keyframes subPop {
    0% { transform: translateY(6px) scale(0.97); opacity: 0.4; }
    100% { transform: translateY(0) scale(1); opacity: 1; }
  }

  /* Right Side Column */
  .side-col {
    display: grid;
    grid-template-rows: auto 1fr auto;
    gap: 10px;
    min-height: 0;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--panel-border);
    border-radius: 12px;
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }
  .card-title {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 800;
    color: var(--muted);
    letter-spacing: 0.1em;
    margin-bottom: 8px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .subagent-rack {
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 155px;
    overflow-y: auto;
  }
  .subagent-empty {
    font-family: var(--mono);
    font-size: 12px;
    color: rgba(139, 149, 201, 0.65);
    padding: 6px 0;
  }
  .subagent-card {
    padding: 7px 9px;
    border-radius: 8px;
    background: rgba(0, 240, 255, 0.08);
    border: 1px solid rgba(0, 240, 255, 0.45);
    font-family: var(--mono);
    font-size: 11.5px;
    animation: subPop 0.3s ease;
  }
  .subagent-card.active {
    box-shadow: 0 0 14px rgba(0, 240, 255, 0.35);
    border-color: var(--cyan);
  }
  .subagent-head {
    display: flex;
    justify-content: space-between;
    font-weight: 800;
    color: var(--cyan);
    margin-bottom: 3px;
  }
  .subagent-last {
    color: #cfd8ff;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .event-list {
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding-right: 2px;
  }
  .ev-item {
    display: grid;
    grid-template-columns: 44px 1fr auto;
    align-items: center;
    gap: 6px;
    padding: 6px 8px;
    border-radius: 8px;
    font-family: var(--mono);
    font-size: 11.5px;
    cursor: pointer;
    border: 1px solid transparent;
    background: rgba(255,255,255,0.02);
    color: #c5cef5;
    transition: background 0.12s, border-color 0.12s;
  }
  .ev-item:hover { background: rgba(120, 140, 255, 0.12); }
  .ev-item.active {
    background: rgba(0, 240, 255, 0.15);
    border-color: var(--cyan);
    color: #fff;
  }
  .ev-item.kind-skill { border-left: 3px solid var(--gold); }
  .ev-item.kind-subagent { border-left: 3px solid var(--cyan); }
  .ev-item.kind-test_pass { border-left: 3px solid var(--green); }
  .ev-item.kind-test_fail, .ev-item.kind-error { border-left: 3px solid var(--red); }
  .ev-item.kind-edit { border-left: 3px solid var(--magenta); }
  .ev-time { color: var(--muted); font-size: 10.5px; }
  .ev-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .ev-dur { color: var(--muted); font-size: 10.5px; }

  .stats-grid {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 6px;
    font-family: var(--mono);
  }
  .stat-cell {
    background: rgba(255,255,255,0.03);
    border: 1px solid rgba(120, 140, 255, 0.14);
    border-radius: 8px;
    padding: 6px 8px;
  }
  .stat-cell .k { font-size: 10px; color: var(--muted); }
  .stat-cell .v { font-size: 14px; font-weight: 800; margin-top: 2px; }
  .ratio-bar {
    height: 7px;
    border-radius: 99px;
    background: rgba(255,255,255,0.08);
    overflow: hidden;
    display: flex;
    margin-top: 8px;
  }
  .ratio-think { background: var(--purple); height: 100%; }
  .ratio-tool { background: var(--cyan); height: 100%; }

  /* Bottom Controls & Seekbar */
  .controls {
    background: var(--panel);
    border: 1px solid var(--panel-border);
    border-radius: 12px;
    padding: 10px 14px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    gap: 8px;
  }
  .seek-wrap {
    position: relative;
    height: 28px;
    display: flex;
    align-items: center;
    cursor: pointer;
    user-select: none;
  }
  .seek-track {
    position: relative;
    width: 100%;
    height: 8px;
    background: rgba(255,255,255,0.1);
    border-radius: 999px;
    overflow: visible;
  }
  .seek-fill {
    height: 100%;
    width: 0%;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--cyan), var(--magenta));
    pointer-events: none;
  }
  .seek-thumb {
    position: absolute;
    top: 50%;
    left: 0%;
    width: 14px;
    height: 14px;
    border-radius: 50%;
    background: #fff;
    border: 2px solid var(--cyan);
    transform: translate(-50%, -50%);
    box-shadow: 0 0 12px var(--cyan);
    pointer-events: none;
  }
  .seek-pin {
    position: absolute;
    top: -6px;
    width: 4px;
    height: 20px;
    border-radius: 2px;
    transform: translateX(-50%);
    pointer-events: none;
    opacity: 0.9;
  }
  .seek-pin.skill { background: var(--gold); box-shadow: 0 0 8px var(--gold); }
  .seek-pin.subagent { background: var(--cyan); box-shadow: 0 0 8px var(--cyan); }
  .seek-pin.test_pass { background: var(--green); box-shadow: 0 0 8px var(--green); }
  .seek-pin.test_fail, .seek-pin.error { background: var(--red); box-shadow: 0 0 8px var(--red); }

  .ctrl-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .btn-group {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }
  button {
    font-family: var(--mono);
    font-size: 12px;
    font-weight: 800;
    border-radius: 8px;
    padding: 6px 11px;
    border: 1px solid rgba(120, 140, 255, 0.32);
    background: rgba(255,255,255,0.06);
    color: var(--text);
    cursor: pointer;
    transition: all 0.14s;
  }
  button:hover { background: rgba(120, 140, 255, 0.22); }
  button.primary {
    background: linear-gradient(135deg, var(--cyan), var(--magenta));
    border-color: transparent;
    color: #060812;
    min-width: 96px;
  }
  button.active {
    background: rgba(0, 240, 255, 0.22);
    border-color: var(--cyan);
    color: var(--cyan);
  }
  button.active-gold {
    background: rgba(255, 212, 59, 0.22);
    border-color: var(--gold);
    color: var(--gold);
  }

  /* Optional Brainrot Corner Runner */
  #brainrot-box {
    position: fixed;
    right: 22px;
    bottom: 138px;
    width: 210px;
    height: 118px;
    border-radius: 12px;
    border: 2px solid var(--magenta);
    background: rgba(8, 10, 22, 0.92);
    box-shadow: 0 0 24px rgba(255, 43, 214, 0.45);
    z-index: 45;
    display: none;
    overflow: hidden;
  }
  #brainrot-box.show { display: block; }
  #brainrot-label {
    position: absolute;
    top: 4px;
    left: 8px;
    font-family: var(--mono);
    font-size: 9px;
    font-weight: 800;
    color: var(--magenta);
    letter-spacing: 0.08em;
    pointer-events: none;
  }
</style>
</head>
<body>
<canvas id="fx-canvas"></canvas>
<div id="vignette-flash"></div>
<div id="cutin">
  <div id="cutin-bar" class="cutin-bar subagent">
    <div id="cutin-kicker" class="cutin-kicker">EVENT</div>
    <div id="cutin-title" class="cutin-title">SUB-AGENT SUMMONED!!</div>
    <div id="cutin-sub" class="cutin-sub"></div>
  </div>
</div>

<div id="brainrot-box">
  <div id="brainrot-label">FOCUS RUNNER // 脳汁維持</div>
  <canvas id="brainrot-canvas" width="210" height="118"></canvas>
</div>

<div class="app">
  <header class="hud">
    <div class="hud-left">
      <span id="rec-pill" class="rec-pill paused"><span class="rec-dot"></span>REC</span>
      <span id="provider-badge" class="provider-badge">LOG</span>
      <span id="vlog-title" class="vlog-title">Agent Vlog Replay</span>
    </div>
    <div class="hud-right">
      <div class="hud-metric">
        <span class="label">REAL TIME</span>
        <span id="timecode" class="val">00:00 / 00:00</span>
      </div>
      <div class="hud-metric">
        <span class="label">TOKENS</span>
        <span id="token-count" class="val">0</span>
      </div>
      <span id="speed-badge" class="speed-badge">x10.0</span>
      <span id="combo-box" class="combo-box">0 COMBO</span>
    </div>
  </header>

  <main class="main-grid">
    <section class="stage">
      <div class="stage-header">
        <div class="stage-badges">
          <span id="stage-actor" class="pill pill-actor">MAIN</span>
          <span id="stage-kind" class="pill pill-kind">READY</span>
          <span id="stage-title" class="stage-title">Press PLAY (Space) to start Agent Vlog!</span>
        </div>
        <span id="stage-dur" class="stage-dur">0.0s</span>
      </div>
      <div id="terminal-wrap" class="terminal-wrap">
        <div class="event-progress-bar"><div id="event-progress-fill" class="event-progress-fill"></div></div>
        <div id="code-view" class="code-view"></div>
      </div>
      <div class="subtitle-bar">
        <span class="sub-tag">VLOG</span>
        <div id="subtitle-text" class="subtitle-text">再生ボタン（または Space）でパイセンの激闘を x10 倍速リプレイ！</div>
      </div>
    </section>

    <aside class="side-col">
      <div class="card">
        <div class="card-title">
          <span>SUB-AGENT MONITOR</span>
          <span id="subagent-count">0 ACTIVE</span>
        </div>
        <div id="subagent-rack" class="subagent-rack">
          <div class="subagent-empty">まだ Sub-Agent は召喚されていません</div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">
          <span>TIMELINE CHAPTERS</span>
          <span id="chapter-count">0 / 0</span>
        </div>
        <div id="event-list" class="event-list"></div>
      </div>

      <div class="card">
        <div class="card-title">
          <span>AUDIT SUMMARY</span>
          <span id="ratio-label">THINK / TOOL</span>
        </div>
        <div class="stats-grid" id="stats-grid"></div>
        <div class="ratio-bar">
          <div id="ratio-think" class="ratio-think" style="width:50%"></div>
          <div id="ratio-tool" class="ratio-tool" style="width:50%"></div>
        </div>
      </div>
    </aside>
  </main>

  <footer class="controls">
    <div id="seek-wrap" class="seek-wrap" title="Click or drag to jump">
      <div id="seek-track" class="seek-track">
        <div id="seek-fill" class="seek-fill"></div>
        <div id="seek-thumb" class="seek-thumb"></div>
      </div>
    </div>
    <div class="ctrl-row">
      <div class="btn-group">
        <button id="btn-play" class="primary">▶ PLAY</button>
        <button id="btn-prev" title="Previous event (←)">⏮</button>
        <button id="btn-next" title="Next event (→)">⏭</button>
        <button class="speed-btn" data-speed="1">x1</button>
        <button class="speed-btn" data-speed="5">x5</button>
        <button class="speed-btn" data-speed="10">x10</button>
        <button class="speed-btn" data-speed="25">x25</button>
        <button class="speed-btn" data-speed="50">x50</button>
      </div>
      <div class="btn-group">
        <button id="btn-warp" class="active-gold" title="Auto-compress long thinking & slow-mo on Skill/Sub-agent">⚡ SMART WARP</button>
        <button id="btn-dopamine" class="active" title="Toggle effect intensity (D)">🧠 DOPAMINE: MAX</button>
        <button id="btn-se" class="active" title="Toggle Web Audio synth SE (M)">🔊 SE: ON</button>
        <button id="btn-brainrot" title="Toggle corner runner widget (B)">🏃 RUNNER</button>
      </div>
    </div>
  </footer>
</div>

<script id="vlog-data" type="application/json">__VLOG_JSON__</script>
<script>
(() => {
  const DATA = JSON.parse(document.getElementById("vlog-data").textContent || "{}");
  const EVENTS = Array.isArray(DATA.events) ? DATA.events : [];
  const STATS = DATA.stats || {};

  // ---- DOM refs ----
  const recPill = document.getElementById("rec-pill");
  const providerBadge = document.getElementById("provider-badge");
  const vlogTitle = document.getElementById("vlog-title");
  const timecodeEl = document.getElementById("timecode");
  const tokenCountEl = document.getElementById("token-count");
  const speedBadge = document.getElementById("speed-badge");
  const comboBox = document.getElementById("combo-box");

  const stageActor = document.getElementById("stage-actor");
  const stageKind = document.getElementById("stage-kind");
  const stageTitle = document.getElementById("stage-title");
  const stageDur = document.getElementById("stage-dur");
  const terminalWrap = document.getElementById("terminal-wrap");
  const eventProgressFill = document.getElementById("event-progress-fill");
  const codeView = document.getElementById("code-view");
  const subtitleText = document.getElementById("subtitle-text");

  const subagentRack = document.getElementById("subagent-rack");
  const subagentCount = document.getElementById("subagent-count");
  const eventListEl = document.getElementById("event-list");
  const chapterCount = document.getElementById("chapter-count");
  const statsGrid = document.getElementById("stats-grid");
  const ratioThink = document.getElementById("ratio-think");
  const ratioTool = document.getElementById("ratio-tool");
  const ratioLabel = document.getElementById("ratio-label");

  const seekWrap = document.getElementById("seek-wrap");
  const seekTrack = document.getElementById("seek-track");
  const seekFill = document.getElementById("seek-fill");
  const seekThumb = document.getElementById("seek-thumb");

  const btnPlay = document.getElementById("btn-play");
  const btnPrev = document.getElementById("btn-prev");
  const btnNext = document.getElementById("btn-next");
  const btnWarp = document.getElementById("btn-warp");
  const btnDopamine = document.getElementById("btn-dopamine");
  const btnSe = document.getElementById("btn-se");
  const btnBrainrot = document.getElementById("btn-brainrot");
  const speedBtns = Array.from(document.querySelectorAll(".speed-btn"));

  const cutinEl = document.getElementById("cutin");
  const cutinBar = document.getElementById("cutin-bar");
  const cutinKicker = document.getElementById("cutin-kicker");
  const cutinTitle = document.getElementById("cutin-title");
  const cutinSub = document.getElementById("cutin-sub");
  const vignette = document.getElementById("vignette-flash");
  const brainrotBox = document.getElementById("brainrot-box");

  // ---- Audio Synth (Web Audio API, zero assets) ----
  let audioCtx = null;
  let seEnabled = true;
  function ensureAudio() {
    if (!seEnabled) return null;
    if (!audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (AC) audioCtx = new AC();
    }
    if (audioCtx && audioCtx.state === "suspended") {
      audioCtx.resume().catch(() => {});
    }
    return audioCtx;
  }
  function playTone(freq, startOffset, dur, type = "triangle", gainPeak = 0.08, slideTo = null) {
    const ctx = ensureAudio();
    if (!ctx) return;
    const now = ctx.currentTime + startOffset;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = type;
    osc.frequency.setValueAtTime(freq, now);
    if (slideTo) osc.frequency.exponentialRampToValueAtTime(slideTo, now + dur);
    gain.gain.setValueAtTime(0.0001, now);
    gain.gain.exponentialRampToValueAtTime(gainPeak, now + 0.015);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + dur);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + dur + 0.02);
  }
  function playEffectSE(effect) {
    if (!seEnabled) return;
    if (effect === "subagent_summon") {
      playTone(330, 0.0, 0.14, "sawtooth", 0.07, 660);
      playTone(660, 0.09, 0.18, "triangle", 0.09, 990);
      playTone(1320, 0.18, 0.28, "sine", 0.08);
    } else if (effect === "skill_burst") {
      [523.25, 659.25, 783.99, 1046.5, 1318.5].forEach((f, i) => {
        playTone(f, i * 0.045, 0.22, "triangle", 0.075);
      });
    } else if (effect === "victory_confetti") {
      [523.25, 659.25, 783.99, 1046.5].forEach((f, i) => {
        playTone(f, i * 0.07, 0.38, "triangle", 0.08);
      });
      playTone(1046.5, 0.28, 0.55, "sine", 0.09);
    } else if (effect === "error_shake") {
      playTone(190, 0.0, 0.16, "sawtooth", 0.09, 110);
      playTone(140, 0.14, 0.22, "sawtooth", 0.09, 80);
    } else if (effect === "combo_spark") {
      playTone(740 + Math.min(state.combo, 15) * 35, 0, 0.06, "triangle", 0.04);
    } else {
      playTone(520, 0, 0.035, "sine", 0.025);
    }
  }

  // ---- Canvas FX Engine (Particles, Confetti, Speedlines) ----
  const fxCanvas = document.getElementById("fx-canvas");
  const fx = fxCanvas.getContext("2d");
  const particles = [];
  let speedlineAlpha = 0;
  let speedlineColor = "#00f0ff";

  function resizeCanvas() {
    fxCanvas.width = window.innerWidth;
    fxCanvas.height = window.innerHeight;
  }
  window.addEventListener("resize", resizeCanvas);
  resizeCanvas();

  function spawnBurst(x, y, colors, count, shape = "circle", speedScale = 1) {
    if (!state.dopamineMax) count = Math.max(8, Math.floor(count * 0.35));
    for (let i = 0; i < count; i++) {
      const ang = Math.random() * Math.PI * 2;
      const spd = (2.5 + Math.random() * 8.5) * speedScale;
      particles.push({
        x,
        y,
        vx: Math.cos(ang) * spd,
        vy: Math.sin(ang) * spd - (shape === "confetti" ? 3.5 : 0),
        size: shape === "confetti" ? 6 + Math.random() * 6 : 2.5 + Math.random() * 4.5,
        color: colors[i % colors.length],
        life: 1,
        decay: 0.012 + Math.random() * 0.018,
        gravity: shape === "confetti" ? 0.14 : 0.04,
        rot: Math.random() * Math.PI * 2,
        vrot: (Math.random() - 0.5) * 0.25,
        shape,
      });
    }
  }

  function triggerFX(ev) {
    const cx = window.innerWidth * 0.5;
    const cy = window.innerHeight * 0.44;
    if (ev.effect === "subagent_summon") {
      showCutin("subagent", "SUB-AGENT SUMMONED!!", ev.target || ev.title, "PARALLEL WORKER ONLINE");
      flashVignette("cyan");
      speedlineColor = "#00f0ff";
      speedlineAlpha = state.dopamineMax ? 0.85 : 0.35;
      spawnBurst(cx, cy, ["#00f0ff", "#ff2bd6", "#ffffff"], 75, "circle", 1.25);
    } else if (ev.effect === "skill_burst") {
      showCutin("skill", "✦ SKILL ACTIVATED ✦", ev.target || ev.title, "PLAYBOOK LOADED");
      flashVignette("gold");
      speedlineColor = "#ffd43b";
      speedlineAlpha = state.dopamineMax ? 0.8 : 0.35;
      spawnBurst(cx, cy, ["#ffd43b", "#9b5cff", "#ffffff", "#00f0ff"], 80, "star", 1.15);
    } else if (ev.effect === "victory_confetti") {
      showCutin("victory", "★ ALL GREEN!! ★", ev.title, "CHECKS PASSED");
      flashVignette("green");
      for (let k = 0; k < 3; k++) {
        spawnBurst(window.innerWidth * (0.25 + k * 0.25), window.innerHeight * 0.3, ["#22f58e", "#00f0ff", "#ffd43b", "#ff2bd6", "#ffffff"], 55, "confetti", 1.15);
      }
    } else if (ev.effect === "error_shake") {
      showCutin("error", "⚠ ALERT / RETRY!", ev.title, "DIAGNOSING FAILURE");
      flashVignette("red");
      if (state.dopamineMax) {
        document.body.classList.remove("shake");
        void document.body.offsetWidth;
        document.body.classList.add("shake");
      }
      spawnBurst(cx, cy, ["#ff3b5c", "#ff922b", "#ffffff"], 42, "circle", 0.9);
    } else if (ev.effect === "warp_think") {
      speedlineColor = "#9b5cff";
      speedlineAlpha = state.dopamineMax ? 0.45 : 0.18;
    } else if (ev.effect === "combo_spark" && state.dopamineMax) {
      spawnBurst(window.innerWidth * 0.35, window.innerHeight * 0.35, ["#ff2bd6", "#00f0ff", "#ffd43b"], 16, "circle", 0.7);
    }
    playEffectSE(ev.effect);
  }

  let cutinTimer = null;
  function showCutin(variant, kicker, title, sub) {
    cutinBar.className = "cutin-bar " + variant;
    cutinKicker.textContent = kicker;
    cutinTitle.textContent = title;
    cutinSub.textContent = sub;
    cutinEl.classList.remove("show");
    void cutinEl.offsetWidth;
    cutinEl.classList.add("show");
    if (cutinTimer) clearTimeout(cutinTimer);
    cutinTimer = setTimeout(() => cutinEl.classList.remove("show"), 1500);
  }

  let vigTimer = null;
  function flashVignette(color) {
    vignette.className = color;
    if (vigTimer) clearTimeout(vigTimer);
    vigTimer = setTimeout(() => { vignette.className = ""; }, 380);
  }

  // ---- Optional Corner Focus Runner (Brainrot Joke Toggle) ----
  const brCanvas = document.getElementById("brainrot-canvas");
  const br = brCanvas.getContext("2d");
  let brPlayerY = 82, brVy = 0, brTicks = 0;
  const brObs = [];
  function drawBrainrot() {
    if (!brainrotBox.classList.contains("show")) return;
    brTicks++;
    br.fillStyle = "rgba(8,10,22,0.45)";
    br.fillRect(0, 0, 210, 118);
    // Ground neon grid
    br.strokeStyle = "#ff2bd6";
    br.lineWidth = 2;
    br.beginPath();
    br.moveTo(0, 96);
    br.lineTo(210, 96);
    br.stroke();
    if (brTicks % 52 === 0) brObs.push({ x: 215, h: 14 + Math.random() * 14 });
    // Auto-jump before obstacle
    const nextOb = brObs.find(o => o.x > 26 && o.x < 68);
    if (nextOb && brPlayerY >= 81) brVy = -6.6;
    brVy += 0.38;
    brPlayerY = Math.min(82, brPlayerY + brVy);
    if (brPlayerY >= 82) brVy = 0;
    // Draw runner ball
    br.fillStyle = "#00f0ff";
    br.shadowColor = "#00f0ff";
    br.shadowBlur = 10;
    br.beginPath();
    br.arc(36, brPlayerY + 7, 7, 0, Math.PI * 2);
    br.fill();
    br.shadowBlur = 0;
    // Draw obstacles
    br.fillStyle = "#ffd43b";
    for (let i = brObs.length - 1; i >= 0; i--) {
      const o = brObs[i];
      o.x -= 3.2;
      br.fillRect(o.x, 96 - o.h, 10, o.h);
      if (o.x < -14) brObs.splice(i, 1);
    }
  }

  // ---- State & Playback Timing ----
  const state = {
    playing: false,
    baseSpeed: Number(DATA.default_speed) || 10,
    smartWarp: true,
    dopamineMax: true,
    idx: 0,
    elapsedInEvent: 0,
    combo: 0,
    lastTs: 0,
  };

  function fmtTime(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return String(m).padStart(2, "0") + ":" + String(r).padStart(2, "0");
  }

  function eventPlaybackSeconds(ev) {
    // Compute how long (in wall-clock seconds) this event takes to play.
    const realDur = Math.max(0.5, Number(ev.duration) || 1.0);
    if (!state.smartWarp) {
      return Math.max(0.18, realDur / state.baseSpeed);
    }
    // Smart Vlog Warp: compress long thinking, give spotlight time to dramatic moments.
    if (ev.effect === "subagent_summon" || ev.effect === "skill_burst" || ev.effect === "victory_confetti") {
      return Math.max(1.75, Math.min(2.6, 1.9 * (10 / Math.max(4, state.baseSpeed)) + 1.1));
    }
    if (ev.effect === "error_shake") {
      return Math.max(1.4, Math.min(2.2, 1.5));
    }
    if (ev.kind === "think") {
      return Math.max(0.65, Math.min(1.6, (realDur / (state.baseSpeed * 2.5)) + 0.55));
    }
    if (ev.kind === "user" || ev.kind === "reply") {
      return Math.max(1.1, Math.min(2.2, 1.45 * (10 / Math.max(5, state.baseSpeed)) + 0.5));
    }
    return Math.max(0.45, Math.min(1.4, realDur / state.baseSpeed + 0.35));
  }

  function effectiveSpeedLabel(ev, playSec) {
    const realDur = Math.max(0.5, Number(ev.duration) || 1.0);
    const ratio = realDur / Math.max(0.05, playSec);
    if (state.smartWarp && (ev.effect === "subagent_summon" || ev.effect === "skill_burst" || ev.effect === "victory_confetti")) {
      return { text: "🎬 SPOTLIGHT", cls: "slow" };
    }
    if (state.smartWarp && ev.kind === "think" && ratio > state.baseSpeed * 1.3) {
      return { text: "⚡ WARP x" + Math.round(ratio) + " >>", cls: "warp" };
    }
    return { text: "x" + state.baseSpeed.toFixed(1), cls: "" };
  }

  function renderCodeDetail(ev, progress) {
    const full = ev.detail || ev.target || ev.title || "";
    const chars = Math.max(1, Math.floor(full.length * Math.min(1, progress * 1.35 + 0.08)));
    const slice = full.slice(0, chars);
    const lines = slice.split("\n");
    codeView.textContent = "";
    const frag = document.createDocumentFragment();
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (ev.kind === "edit" && line.startsWith("+")) {
        const span = document.createElement("span");
        span.className = "diff-add";
        span.textContent = line;
        frag.appendChild(span);
      } else if (ev.kind === "edit" && line.startsWith("-")) {
        const span = document.createElement("span");
        span.className = "diff-del";
        span.textContent = line;
        frag.appendChild(span);
      } else if (line.startsWith("@@") || line.startsWith("$ ")) {
        const span = document.createElement("span");
        span.className = "diff-hdr";
        span.textContent = line;
        frag.appendChild(span);
      } else {
        frag.appendChild(document.createTextNode(line + (i < lines.length - 1 ? "\n" : "")));
      }
    }
    if (progress < 0.92 && state.playing) {
      const caret = document.createElement("span");
      caret.className = "cursor-caret";
      frag.appendChild(caret);
    }
    codeView.appendChild(frag);
    terminalWrap.scrollTop = terminalWrap.scrollHeight;
  }

  function updateDerivedPanels(uptoIndex) {
    let combo = 0;
    let tokSum = 0;
    const subMap = new Map();

    for (let i = 0; i <= uptoIndex && i < EVENTS.length; i++) {
      const e = EVENTS[i];
      tokSum += (e.input_tokens || 0) + (e.output_tokens || 0);
      if (e.kind === "test_fail" || e.kind === "error") {
        combo = 0;
      } else if (["read", "edit", "command", "skill", "subagent", "test_pass"].includes(e.kind)) {
        combo++;
      }
      if (e.kind === "subagent") {
        const name = e.target || e.title;
        subMap.set(name, { name, last: e.caption, active: i === uptoIndex, count: (subMap.get(name)?.count || 0) + 1 });
      } else if (e.is_subagent) {
        const name = e.actor.replace(/^SUB:/, "");
        subMap.set(name, { name, last: e.title, active: i === uptoIndex, count: (subMap.get(name)?.count || 0) + 1 });
      }
    }

    state.combo = combo;
    tokenCountEl.textContent = tokSum.toLocaleString();
    comboBox.textContent = combo >= 7 ? "🔥 " + combo + " FEVER!" : combo + " COMBO";
    comboBox.classList.toggle("fever", combo >= 7);
    comboBox.classList.remove("pop");
    void comboBox.offsetWidth;
    if (combo > 0) comboBox.classList.add("pop");

    // Update Sub-Agent Monitor
    subagentCount.textContent = subMap.size + " SUMMONED";
    subagentRack.textContent = "";
    if (subMap.size === 0) {
      const empty = document.createElement("div");
      empty.className = "subagent-empty";
      empty.textContent = "まだ Sub-Agent は召喚されていません";
      subagentRack.appendChild(empty);
    } else {
      subMap.forEach((info) => {
        const card = document.createElement("div");
        card.className = "subagent-card" + (info.active ? " active" : "");
        const head = document.createElement("div");
        head.className = "subagent-head";
        const nm = document.createElement("span");
        nm.textContent = "⚡ " + info.name;
        const cnt = document.createElement("span");
        cnt.textContent = info.count + " ops";
        head.append(nm, cnt);
        const last = document.createElement("div");
        last.className = "subagent-last";
        last.textContent = info.last;
        card.append(head, last);
        subagentRack.appendChild(card);
      });
    }
  }

  function enterEvent(index, fireEffects = true) {
    if (EVENTS.length === 0) return;
    state.idx = Math.max(0, Math.min(EVENTS.length - 1, index));
    state.elapsedInEvent = 0;
    const ev = EVENTS[state.idx];

    updateDerivedPanels(state.idx);

    stageActor.textContent = ev.actor || "MAIN";
    stageActor.className = "pill pill-actor" + (ev.is_subagent ? " sub" : ev.actor === "USER" ? " user" : "");
    stageKind.textContent = (ev.kind || "event").toUpperCase();
    stageKind.className = "pill pill-kind " + (ev.kind || "");
    stageTitle.textContent = ev.title || "";
    stageDur.textContent = (Number(ev.duration) || 0).toFixed(1) + "s";

    subtitleText.textContent = ev.caption || ev.title || "";
    subtitleText.classList.remove("pop");
    void subtitleText.offsetWidth;
    subtitleText.classList.add("pop");

    chapterCount.textContent = (state.idx + 1) + " / " + EVENTS.length;
    const items = eventListEl.querySelectorAll(".ev-item");
    items.forEach((el, i) => {
      el.classList.toggle("active", i === state.idx);
      if (i === state.idx) el.scrollIntoView({ block: "nearest" });
    });

    const playSec = eventPlaybackSeconds(ev);
    const sp = effectiveSpeedLabel(ev, playSec);
    speedBadge.textContent = sp.text;
    speedBadge.className = "speed-badge " + sp.cls;

    renderCodeDetail(ev, fireEffects ? 0.05 : 1.0);
    updateSeekUI(0);
    if (fireEffects) triggerFX(ev);
  }

  function updateSeekUI(progressInEvent) {
    if (EVENTS.length === 0) return;
    const ev = EVENTS[state.idx];
    const totalReal = Math.max(1, Number(STATS.total_real_seconds) || 1);
    const curReal = Math.min(totalReal, (Number(ev.t_offset) || 0) + (Number(ev.duration) || 0) * progressInEvent);
    timecodeEl.textContent = fmtTime(curReal) + " / " + fmtTime(totalReal);

    const pct = ((state.idx + progressInEvent) / EVENTS.length) * 100;
    seekFill.style.width = pct + "%";
    seekThumb.style.left = pct + "%";
    eventProgressFill.style.width = (progressInEvent * 100) + "%";
  }

  // ---- Init static UI ----
  vlogTitle.textContent = DATA.title || "Agent Vlog Replay";
  providerBadge.textContent = (DATA.provider || "log").toUpperCase();

  // Populate event list & seekbar pins
  EVENTS.forEach((ev, i) => {
    const row = document.createElement("div");
    row.className = "ev-item kind-" + ev.kind;
    const t = document.createElement("span");
    t.className = "ev-time";
    t.textContent = fmtTime(ev.t_offset || 0);
    const n = document.createElement("span");
    n.className = "ev-name";
    n.textContent = ev.title || ev.kind;
    const d = document.createElement("span");
    d.className = "ev-dur";
    d.textContent = (Number(ev.duration) || 0).toFixed(0) + "s";
    row.append(t, n, d);
    row.addEventListener("click", () => {
      ensureAudio();
      enterEvent(i, true);
    });
    eventListEl.appendChild(row);

    if (["skill", "subagent", "test_pass", "test_fail", "error"].includes(ev.kind)) {
      const pin = document.createElement("div");
      pin.className = "seek-pin " + ev.kind;
      pin.style.left = (((i + 0.5) / EVENTS.length) * 100) + "%";
      seekTrack.appendChild(pin);
    }
  });

  // Populate summary stats
  const statCells = [
    ["TOTAL", fmtTime(STATS.total_real_seconds || 0)],
    ["TOOLS", String(STATS.tool_calls || 0)],
    ["SUB-AG", String(STATS.subagent_spawns || 0)],
    ["SKILLS", String(STATS.skill_triggers || 0)],
    ["EDITS", String(STATS.edits || 0)],
    ["MAX CMB", String(STATS.max_combo || 0)],
  ];
  statCells.forEach(([k, v]) => {
    const c = document.createElement("div");
    c.className = "stat-cell";
    const kl = document.createElement("div");
    kl.className = "k";
    kl.textContent = k;
    const vl = document.createElement("div");
    vl.className = "v";
    vl.textContent = v;
    c.append(kl, vl);
    statsGrid.appendChild(c);
  });
  const thSec = Number(STATS.thinking_seconds) || 0;
  const tlSec = Number(STATS.tool_seconds) || 0;
  const sumSec = Math.max(0.1, thSec + tlSec);
  const thinkPct = Math.round((thSec / sumSec) * 100);
  ratioThink.style.width = thinkPct + "%";
  ratioTool.style.width = (100 - thinkPct) + "%";
  ratioLabel.textContent = "THINK " + thinkPct + "% / TOOL " + (100 - thinkPct) + "%";

  function syncSpeedButtons() {
    speedBtns.forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.speed) === state.baseSpeed);
    });
  }
  syncSpeedButtons();

  // ---- Controls ----
  function setPlaying(flag) {
    state.playing = flag;
    btnPlay.textContent = flag ? "⏸ PAUSE" : "▶ PLAY";
    recPill.classList.toggle("paused", !flag);
    if (flag) {
      ensureAudio();
      if (state.idx >= EVENTS.length - 1 && state.elapsedInEvent >= eventPlaybackSeconds(EVENTS[state.idx] || {})) {
        enterEvent(0, true);
      } else if (state.elapsedInEvent === 0 && EVENTS.length > 0) {
        triggerFX(EVENTS[state.idx]);
      }
    }
  }

  btnPlay.addEventListener("click", () => setPlaying(!state.playing));
  btnPrev.addEventListener("click", () => { ensureAudio(); enterEvent(state.idx - 1, true); });
  btnNext.addEventListener("click", () => { ensureAudio(); enterEvent(state.idx + 1, true); });
  speedBtns.forEach((b) => {
    b.addEventListener("click", () => {
      state.baseSpeed = Number(b.dataset.speed) || 10;
      syncSpeedButtons();
      if (EVENTS[state.idx]) {
        const sp = effectiveSpeedLabel(EVENTS[state.idx], eventPlaybackSeconds(EVENTS[state.idx]));
        speedBadge.textContent = sp.text;
        speedBadge.className = "speed-badge " + sp.cls;
      }
    });
  });
  btnWarp.addEventListener("click", () => {
    state.smartWarp = !state.smartWarp;
    btnWarp.classList.toggle("active-gold", state.smartWarp);
  });
  btnDopamine.addEventListener("click", () => {
    state.dopamineMax = !state.dopamineMax;
    btnDopamine.classList.toggle("active", state.dopamineMax);
    btnDopamine.textContent = state.dopamineMax ? "🧠 DOPAMINE: MAX" : "🧠 DOPAMINE: CHILL";
  });
  btnSe.addEventListener("click", () => {
    seEnabled = !seEnabled;
    btnSe.classList.toggle("active", seEnabled);
    btnSe.textContent = seEnabled ? "🔊 SE: ON" : "🔇 SE: OFF";
  });
  btnBrainrot.addEventListener("click", () => {
    brainrotBox.classList.toggle("show");
    btnBrainrot.classList.toggle("active", brainrotBox.classList.contains("show"));
  });

  function seekFromPointer(clientX) {
    if (EVENTS.length === 0) return;
    const rect = seekTrack.getBoundingClientRect();
    const frac = Math.max(0, Math.min(0.9999, (clientX - rect.left) / Math.max(1, rect.width)));
    const targetIdx = Math.floor(frac * EVENTS.length);
    enterEvent(targetIdx, true);
  }
  let draggingSeek = false;
  seekWrap.addEventListener("pointerdown", (e) => {
    draggingSeek = true;
    ensureAudio();
    seekFromPointer(e.clientX);
  });
  window.addEventListener("pointermove", (e) => {
    if (draggingSeek) seekFromPointer(e.clientX);
  });
  window.addEventListener("pointerup", () => { draggingSeek = false; });

  window.addEventListener("keydown", (e) => {
    if (e.target && ["INPUT", "TEXTAREA"].includes(e.target.tagName)) return;
    if (e.code === "Space") { e.preventDefault(); setPlaying(!state.playing); }
    else if (e.code === "ArrowLeft") { e.preventDefault(); enterEvent(state.idx - 1, true); }
    else if (e.code === "ArrowRight") { e.preventDefault(); enterEvent(state.idx + 1, true); }
    else if (["1","2","3","4","5"].includes(e.key)) {
      const map = { "1": 1, "2": 5, "3": 10, "4": 25, "5": 50 };
      state.baseSpeed = map[e.key];
      syncSpeedButtons();
    } else if (e.key.toLowerCase() === "m") { btnSe.click(); }
    else if (e.key.toLowerCase() === "d") { btnDopamine.click(); }
    else if (e.key.toLowerCase() === "b") { btnBrainrot.click(); }
  });

  // ---- Main RAF Loop ----
  function tick(ts) {
    const dt = state.lastTs ? Math.min(0.1, (ts - state.lastTs) / 1000) : 0;
    state.lastTs = ts;

    // Playback step
    if (state.playing && EVENTS.length > 0) {
      const ev = EVENTS[state.idx];
      const playSec = eventPlaybackSeconds(ev);
      state.elapsedInEvent += dt;
      const prog = Math.min(1, state.elapsedInEvent / playSec);
      renderCodeDetail(ev, prog);
      updateSeekUI(prog);
      if (state.elapsedInEvent >= playSec) {
        if (state.idx + 1 < EVENTS.length) {
          enterEvent(state.idx + 1, true);
        } else {
          setPlaying(false);
        }
      }
    }

    // Draw FX Canvas
    fx.clearRect(0, 0, fxCanvas.width, fxCanvas.height);
    if (speedlineAlpha > 0.01) {
      const cx = fxCanvas.width / 2;
      const cy = fxCanvas.height / 2;
      const maxR = Math.hypot(cx, cy);
      fx.save();
      fx.strokeStyle = speedlineColor;
      fx.globalAlpha = speedlineAlpha * 0.42;
      for (let i = 0; i < 48; i++) {
        const ang = (i / 48) * Math.PI * 2 + (ts * 0.0012);
        const r0 = maxR * (0.48 + ((i * 19) % 10) * 0.02);
        fx.lineWidth = 1.5 + (i % 3);
        fx.beginPath();
        fx.moveTo(cx + Math.cos(ang) * r0, cy + Math.sin(ang) * r0);
        fx.lineTo(cx + Math.cos(ang) * maxR * 1.15, cy + Math.sin(ang) * maxR * 1.15);
        fx.stroke();
      }
      fx.restore();
      speedlineAlpha *= 0.94;
    }

    for (let i = particles.length - 1; i >= 0; i--) {
      const p = particles[i];
      p.x += p.vx;
      p.y += p.vy;
      p.vy += p.gravity;
      p.vx *= 0.99;
      p.rot += p.vrot;
      p.life -= p.decay;
      if (p.life <= 0) {
        particles.splice(i, 1);
        continue;
      }
      fx.save();
      fx.globalAlpha = Math.max(0, p.life);
      fx.fillStyle = p.color;
      fx.translate(p.x, p.y);
      fx.rotate(p.rot);
      if (p.shape === "confetti") {
        fx.fillRect(-p.size / 2, -p.size / 4, p.size, p.size / 2);
      } else if (p.shape === "star") {
        fx.beginPath();
        for (let s = 0; s < 5; s++) {
          const a = (s * 4 * Math.PI) / 5;
          fx.lineTo(Math.cos(a) * p.size, Math.sin(a) * p.size);
        }
        fx.closePath();
        fx.fill();
      } else {
        fx.beginPath();
        fx.arc(0, 0, p.size, 0, Math.PI * 2);
        fx.fill();
      }
      fx.restore();
    }

    drawBrainrot();
    requestAnimationFrame(tick);
  }

  if (EVENTS.length > 0) {
    enterEvent(0, false);
  }
  requestAnimationFrame(tick);
})();
</script>
</body>
</html>
"""


def render_vlog_html(timeline: VlogTimeline) -> str:
    """Render a self-contained standalone HTML player for the given VlogTimeline."""
    safe_title = html.escape(timeline.title or "Agent Vlog Replay")
    payload_json = json_for_html_script(timeline.to_dict())
    return _HTML_TEMPLATE.replace("__PAGE_TITLE__", safe_title).replace("__VLOG_JSON__", payload_json)
