import { useEffect, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import {
  CalendarClock,
  CalendarDays,
  ChevronLeft,
  ChevronRight,
  Clock,
  Flag,
  Play,
  StickyNote,
  Target,
  X,
} from "lucide-react";
import type { CardDetailProps, CardPlugin, CardPreviewProps } from "../registry";
import "./CalendarPlugin.css";

/* ------------------------------------------------------------------ */
/* Payload                                                            */
/* ------------------------------------------------------------------ */

type Priority = "low" | "medium" | "high" | "urgent";

interface CalendarPayload {
  /** `YYYY-MM-DD`。未設定は空文字。 */
  start_date?: string;
  /** `YYYY-MM-DD`。未設定は空文字。 */
  due_date?: string;
  /** `HH:MM` (24h)。未設定ならキー自体を持たない。 */
  due_time?: string;
  /** 未設定ならキー自体を持たない。 */
  priority?: Priority;
  notes?: string;
}

type Mode = "due" | "start";
type Tone = "muted" | "ok" | "accent" | "warn" | "danger";
type Band = "none" | "from" | "mid" | "to";

const DAY_MS = 86_400_000;
const WEEKDAYS = ["日", "月", "火", "水", "木", "金", "土"] as const;

const PRIORITIES: ReadonlyArray<{ value: Priority; label: string }> = [
  { value: "low", label: "低" },
  { value: "medium", label: "中" },
  { value: "high", label: "高" },
  { value: "urgent", label: "緊急" },
];

const TIME_PRESETS = ["09:00", "12:00", "18:00"] as const;

/* ------------------------------------------------------------------ */
/* Date helpers (すべてローカルタイムゾーン基準)                       */
/* ------------------------------------------------------------------ */

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

function toYmd(date: Date): string {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

function parseYmd(value: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!m) return null;
  const date = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return toYmd(date) === value ? date : null;
}

function addDays(date: Date, days: number): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
}

function diffDays(from: Date, to: Date): number {
  return Math.round((to.getTime() - from.getTime()) / DAY_MS);
}

function shortDate(date: Date): string {
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

function longDate(date: Date): string {
  return `${date.getMonth() + 1}月${date.getDate()}日 (${WEEKDAYS[date.getDay()]})`;
}

function readYmd(value: unknown): string {
  return typeof value === "string" && parseYmd(value) ? value : "";
}

function readTime(value: unknown): string {
  return typeof value === "string" && /^([01]\d|2[0-3]):[0-5]\d$/.test(value) ? value : "";
}

function readPriority(value: unknown): Priority | undefined {
  return PRIORITIES.find((p) => p.value === value)?.value;
}

/* ------------------------------------------------------------------ */
/* Schedule model                                                     */
/* ------------------------------------------------------------------ */

interface Schedule {
  startYmd: string;
  dueYmd: string;
  dueTime: string;
  priority: Priority | undefined;
  start: Date | null;
  due: Date | null;
}

function readSchedule(payload: CalendarPayload): Schedule {
  const startYmd = readYmd(payload.start_date);
  const dueYmd = readYmd(payload.due_date);
  return {
    startYmd,
    dueYmd,
    dueTime: readTime(payload.due_time),
    priority: readPriority(payload.priority),
    start: parseYmd(startYmd),
    due: parseYmd(dueYmd),
  };
}

/** 締切の瞬間。時刻指定がなければ締切日の終わり (翌日 0:00)。 */
function deadlineOf(due: Date, dueTime: string): Date {
  if (!dueTime) return addDays(due, 1);
  const [h, m] = dueTime.split(":").map(Number);
  return new Date(due.getFullYear(), due.getMonth(), due.getDate(), h, m);
}

interface DueStatus {
  tone: Tone;
  /** 詳細ビューのバッジ文言 */
  label: string;
  /** バッジ横の補足 */
  detail: string;
  /** ボードのチップ用の短い文言 */
  short: string;
}

function dueStatus(due: Date | null, dueTime: string, now: Date): DueStatus {
  if (!due)
    return { tone: "muted", label: "締切未設定", detail: "カレンダーから日付を選択", short: "" };
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const diff = diffDays(today, due);
  if (diff < 0) {
    return {
      tone: "danger",
      label: "期限切れ",
      detail: `${-diff} 日超過`,
      short: `${-diff}日超過`,
    };
  }
  if (diff === 0) {
    if (dueTime && now.getTime() >= deadlineOf(due, dueTime).getTime()) {
      return {
        tone: "danger",
        label: "期限切れ",
        detail: `${dueTime} を過ぎています`,
        short: "期限切れ",
      };
    }
    return {
      tone: "warn",
      label: "今日が締切",
      detail: dueTime ? `${dueTime} まで` : "本日中",
      short: "今日",
    };
  }
  if (diff <= 7) {
    return {
      tone: diff <= 3 ? "warn" : "accent",
      label: `あと ${diff} 日`,
      detail: diff === 1 ? "明日が締切" : "締切が近づいています",
      short: `あと${diff}日`,
    };
  }
  return { tone: "ok", label: "余裕あり", detail: `あと ${diff} 日`, short: `あと${diff}日` };
}

interface Progress {
  /** 0–100 */
  percent: number;
  totalDays: number;
  caption: string;
}

function scheduleProgress(
  start: Date | null,
  due: Date | null,
  dueTime: string,
  now: Date,
): Progress | null {
  if (!start || !due || due.getTime() < start.getTime()) return null;
  const from = start.getTime();
  const to = deadlineOf(due, dueTime).getTime();
  const span = Math.max(to - from, 1);
  const percent = Math.min(100, Math.max(0, ((now.getTime() - from) / span) * 100));
  const totalDays = diffDays(start, due) + 1;
  let caption: string;
  if (now.getTime() < from) {
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    caption = `開始まで ${diffDays(today, start)} 日`;
  } else if (percent >= 100) {
    caption = "期間終了";
  } else {
    caption = `経過 ${Math.round(percent)}%`;
  }
  return { percent, totalDays, caption };
}

/** 日付を 1 つ設定する。開始 > 締切になった場合は、いま触っていない側を外す。 */
function applyDate(prev: CalendarPayload, field: Mode, ymd: string): CalendarPayload {
  const next: CalendarPayload = { ...prev };
  if (field === "due") next.due_date = ymd;
  else next.start_date = ymd;
  const start = readYmd(next.start_date);
  const due = readYmd(next.due_date);
  if (start && due && start > due) {
    if (field === "due") next.start_date = "";
    else next.due_date = "";
  }
  if (!readYmd(next.due_date)) delete next.due_time;
  return next;
}

function applyTime(prev: CalendarPayload, time: string): CalendarPayload {
  const next: CalendarPayload = { ...prev };
  if (time) next.due_time = time;
  else delete next.due_time;
  return next;
}

function applyPriority(prev: CalendarPayload, priority: Priority | undefined): CalendarPayload {
  const next: CalendarPayload = { ...prev };
  if (priority) next.priority = priority;
  else delete next.priority;
  return next;
}

/* ------------------------------------------------------------------ */
/* Hooks                                                              */
/* ------------------------------------------------------------------ */

/** 分単位で更新される現在時刻 (カウントダウンと進捗バーを生かしておく)。 */
function useNow(): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 60_000);
    return () => window.clearInterval(id);
  }, []);
  return now;
}

/* ------------------------------------------------------------------ */
/* Board preview                                                      */
/* ------------------------------------------------------------------ */

function CalendarPreview({ payload }: CardPreviewProps<CalendarPayload>) {
  const now = useNow();
  const { start, due, dueTime, priority } = readSchedule(payload);
  if (!start && !due && !priority) return null;

  const status = dueStatus(due, dueTime, now);
  const progress = scheduleProgress(start, due, dueTime, now);
  const priorityLabel = PRIORITIES.find((p) => p.value === priority)?.label;

  let chipText = "日付未設定";
  if (due) chipText = status.short ? `${shortDate(due)} · ${status.short}` : shortDate(due);
  else if (start) chipText = `${shortDate(start)} 開始`;

  return (
    <div className="calp-preview" data-tone={status.tone}>
      <div className="calp-preview-row">
        <span className="calp-preview-chip">
          <CalendarDays size={12} aria-hidden="true" />
          <span>{chipText}</span>
          {due && dueTime ? <span className="calp-preview-time">{dueTime}</span> : null}
        </span>
        {priority ? (
          <span
            className="calp-priority-dot"
            data-priority={priority}
            role="img"
            aria-label={`優先度: ${priorityLabel}`}
            title={`優先度: ${priorityLabel}`}
          />
        ) : null}
      </div>
      {progress ? (
        <div
          className="calp-preview-bar"
          role="progressbar"
          aria-label="スケジュール経過"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(progress.percent)}
        >
          <span className="calp-preview-bar-fill" style={{ width: `${progress.percent}%` }} />
        </div>
      ) : null}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Detail view                                                        */
/* ------------------------------------------------------------------ */

interface DayCell {
  ymd: string;
  day: number;
  weekday: number;
  outside: boolean;
}

function buildMonthCells(year: number, month0: number): DayCell[] {
  const first = new Date(year, month0, 1);
  const gridStart = addDays(first, -first.getDay());
  return Array.from({ length: 42 }, (_, i) => {
    const date = addDays(gridStart, i);
    return {
      ymd: toYmd(date),
      day: date.getDate(),
      weekday: date.getDay(),
      outside: date.getMonth() !== month0,
    };
  });
}

function bandFor(ymd: string, from: string, to: string): Band {
  if (!from || !to || from >= to) return "none";
  if (ymd === from) return "from";
  if (ymd === to) return "to";
  return ymd > from && ymd < to ? "mid" : "none";
}

function CalendarDetail({ card, payload, updatePayload }: CardDetailProps<CalendarPayload>) {
  const now = useNow();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const todayYmd = toYmd(today);

  const { startYmd, dueYmd, dueTime, priority, start, due } = readSchedule(payload);
  const notes = typeof payload.notes === "string" ? payload.notes : "";

  const [mode, setMode] = useState<Mode>("due");
  const [view, setView] = useState(() => {
    const anchor = due ?? start ?? new Date();
    return { year: anchor.getFullYear(), month: anchor.getMonth() };
  });
  const [hoverYmd, setHoverYmd] = useState("");
  const [cursorYmd, setCursorYmd] = useState("");

  const gridRef = useRef<HTMLDivElement>(null);
  const focusPending = useRef(false);

  // キーボード移動で月をまたいだあと、描画し直されたセルにフォーカスを戻す。
  useEffect(() => {
    if (!focusPending.current || !cursorYmd) return;
    focusPending.current = false;
    gridRef.current?.querySelector<HTMLButtonElement>(`[data-ymd="${cursorYmd}"]`)?.focus();
  }, [cursorYmd, view]);

  const idBase = `calp-${card.id}`;
  const cells = buildMonthCells(view.year, view.month);
  const isCurrentMonth = view.year === today.getFullYear() && view.month === today.getMonth();

  const status = dueStatus(due, dueTime, now);
  const progress = scheduleProgress(start, due, dueTime, now);

  const reveal = (date: Date) => setView({ year: date.getFullYear(), month: date.getMonth() });
  const shiftMonth = (delta: number) => {
    const next = new Date(view.year, view.month + delta, 1);
    reveal(next);
  };

  const setDate = (field: Mode, ymd: string) => {
    updatePayload((prev) => applyDate(prev, field, ymd));
    const date = parseYmd(ymd);
    if (date) reveal(date);
  };

  const pickDay = (ymd: string) => {
    const current = mode === "due" ? dueYmd : startYmd;
    setCursorYmd(ymd);
    if (current === ymd) {
      setDate(mode, "");
      return;
    }
    setDate(mode, ymd);
    // 開始日を決めたら、そのまま締切日を選べるようにする。
    if (mode === "start") setMode("due");
  };

  const clearAll = () => {
    updatePayload((prev) => {
      const next: CalendarPayload = { ...prev, start_date: "", due_date: "" };
      delete next.due_time;
      return next;
    });
  };

  const presets: ReadonlyArray<{ label: string; date: Date }> = [
    { label: "今日", date: today },
    { label: "明日", date: addDays(today, 1) },
    { label: "+3日", date: addDays(today, 3) },
    { label: "来週", date: addDays(today, (8 - today.getDay()) % 7 || 7) },
    { label: "今月末", date: new Date(today.getFullYear(), today.getMonth() + 1, 0) },
  ];
  const targetYmd = mode === "due" ? dueYmd : startYmd;

  // ホバー中は「選んだらこうなる」範囲を先に見せる。
  let rangeFrom = startYmd;
  let rangeTo = dueYmd;
  let previewing = false;
  if (hoverYmd) {
    if (mode === "due" && startYmd && hoverYmd > startYmd && hoverYmd !== dueYmd) {
      rangeTo = hoverYmd;
      previewing = true;
    } else if (mode === "start" && dueYmd && hoverYmd < dueYmd && hoverYmd !== startYmd) {
      rangeFrom = hoverYmd;
      previewing = true;
    }
  }

  const visible = new Set(cells.map((c) => c.ymd));
  const firstOfMonth = toYmd(new Date(view.year, view.month, 1));
  const tabStop =
    [cursorYmd, targetYmd, todayYmd].find((ymd) => ymd !== "" && visible.has(ymd)) ?? firstOfMonth;

  const onGridKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const origin = parseYmd((event.target as HTMLElement).dataset.ymd ?? "");
    if (!origin) return;
    let next: Date;
    switch (event.key) {
      case "ArrowLeft":
        next = addDays(origin, -1);
        break;
      case "ArrowRight":
        next = addDays(origin, 1);
        break;
      case "ArrowUp":
        next = addDays(origin, -7);
        break;
      case "ArrowDown":
        next = addDays(origin, 7);
        break;
      case "Home":
        next = addDays(origin, -origin.getDay());
        break;
      case "End":
        next = addDays(origin, 6 - origin.getDay());
        break;
      case "PageUp":
      case "PageDown": {
        const delta = event.key === "PageUp" ? -1 : 1;
        const lastDay = new Date(origin.getFullYear(), origin.getMonth() + delta + 1, 0).getDate();
        next = new Date(
          origin.getFullYear(),
          origin.getMonth() + delta,
          Math.min(origin.getDate(), lastDay),
        );
        break;
      }
      default:
        return;
    }
    event.preventDefault();
    focusPending.current = true;
    setCursorYmd(toYmd(next));
    if (!visible.has(toYmd(next)) || event.key === "PageUp" || event.key === "PageDown")
      reveal(next);
  };

  return (
    <div className="calp">
      <div className="calp-layout">
        {/* ---------------- 左: 月カレンダー ---------------- */}
        <section className="calp-panel calp-calendar" aria-label="カレンダー">
          <header className="calp-cal-head">
            <h4 className="calp-month" aria-live="polite">
              <span className="calp-month-num">{view.month + 1}月</span>
              <span className="calp-month-year">{view.year}</span>
            </h4>
            <div className="calp-cal-nav">
              <button
                type="button"
                className="calp-today-btn"
                onClick={() => reveal(today)}
                disabled={isCurrentMonth}
              >
                今月へ
              </button>
              <button
                type="button"
                className="calp-icon-btn"
                onClick={() => shiftMonth(-1)}
                aria-label="前の月"
              >
                <ChevronLeft size={16} aria-hidden="true" />
              </button>
              <button
                type="button"
                className="calp-icon-btn"
                onClick={() => shiftMonth(1)}
                aria-label="次の月"
              >
                <ChevronRight size={16} aria-hidden="true" />
              </button>
            </div>
          </header>

          <div
            className="calp-mode"
            data-mode={mode}
            role="group"
            aria-label="カレンダーで選ぶ日付"
          >
            <button
              type="button"
              className="calp-mode-btn"
              aria-pressed={mode === "due"}
              onClick={() => setMode("due")}
            >
              <Target size={13} aria-hidden="true" />
              <span>締切日を選ぶ</span>
              <span className="calp-mode-value">{due ? shortDate(due) : "—"}</span>
            </button>
            <button
              type="button"
              className="calp-mode-btn"
              aria-pressed={mode === "start"}
              onClick={() => setMode("start")}
            >
              <Play size={13} aria-hidden="true" />
              <span>開始日を選ぶ</span>
              <span className="calp-mode-value">{start ? shortDate(start) : "—"}</span>
            </button>
          </div>

          <div className="calp-weekdays" aria-hidden="true">
            {WEEKDAYS.map((w, i) => (
              <span
                key={w}
                className={i === 0 || i === 6 ? "calp-weekday is-weekend" : "calp-weekday"}
              >
                {w}
              </span>
            ))}
          </div>

          <div
            ref={gridRef}
            className={previewing ? "calp-grid is-previewing" : "calp-grid"}
            role="group"
            aria-label={`${view.year}年${view.month + 1}月`}
            onKeyDown={onGridKeyDown}
            onMouseLeave={() => setHoverYmd("")}
          >
            {cells.map((cell) => {
              const isStart = cell.ymd === startYmd;
              const isDue = cell.ymd === dueYmd;
              const isToday = cell.ymd === todayYmd;
              const classes = ["calp-day"];
              if (cell.outside) classes.push("is-outside");
              if (cell.weekday === 0 || cell.weekday === 6) classes.push("is-weekend");
              if (isToday) classes.push("is-today");
              if (isStart) classes.push("is-start");
              if (isDue) classes.push("is-due");
              if (previewing && cell.ymd === hoverYmd) classes.push("is-ghost");

              const date = parseYmd(cell.ymd);
              const labelParts = [date ? `${date.getFullYear()}年${longDate(date)}` : cell.ymd];
              if (isToday) labelParts.push("今日");
              if (isStart) labelParts.push("開始日");
              if (isDue) labelParts.push("締切日");

              return (
                <button
                  key={cell.ymd}
                  type="button"
                  className={classes.join(" ")}
                  data-ymd={cell.ymd}
                  data-band={bandFor(cell.ymd, rangeFrom, rangeTo)}
                  tabIndex={cell.ymd === tabStop ? 0 : -1}
                  aria-label={labelParts.join("、")}
                  aria-pressed={isStart || isDue}
                  aria-current={isToday ? "date" : undefined}
                  onClick={() => pickDay(cell.ymd)}
                  onMouseEnter={() => setHoverYmd(cell.ymd)}
                  onFocus={() => setCursorYmd(cell.ymd)}
                >
                  <span className="calp-day-num">{cell.day}</span>
                </button>
              );
            })}
          </div>

          <footer className="calp-legend" aria-hidden="true">
            <span className="calp-legend-item">
              <i className="calp-legend-swatch is-start" />
              開始
            </span>
            <span className="calp-legend-item">
              <i className="calp-legend-swatch is-due" />
              締切
            </span>
            <span className="calp-legend-item">
              <i className="calp-legend-swatch is-today" />
              今日
            </span>
            <span className="calp-legend-hint">もう一度クリックで解除</span>
          </footer>
        </section>

        {/* ---------------- 右: スケジュール操作 ---------------- */}
        <div className="calp-side">
          <section
            className="calp-panel calp-telemetry"
            data-tone={status.tone}
            aria-label="スケジュール状況"
          >
            <div className="calp-telemetry-head">
              <span className="calp-badge">
                <span className="calp-badge-dot" aria-hidden="true" />
                {status.label}
              </span>
              <span className="calp-telemetry-detail">{status.detail}</span>
            </div>
            <div className="calp-due-line">
              <CalendarClock size={15} aria-hidden="true" />
              {due ? (
                <span className="calp-due-text">
                  {longDate(due)}
                  {dueTime ? <span className="calp-due-time">{dueTime}</span> : null}
                </span>
              ) : (
                <span className="calp-due-text is-empty">締切日がまだありません</span>
              )}
            </div>
            {progress && start && due ? (
              <div className="calp-timeline">
                <div
                  className="calp-timeline-track"
                  role="progressbar"
                  aria-label="開始から締切までの経過"
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={Math.round(progress.percent)}
                >
                  <span className="calp-timeline-fill" style={{ width: `${progress.percent}%` }} />
                  <span className="calp-timeline-knob" style={{ left: `${progress.percent}%` }} />
                </div>
                <div className="calp-timeline-meta">
                  <span>{shortDate(start)}</span>
                  <span className="calp-timeline-caption">
                    {progress.caption} · 全 {progress.totalDays} 日間
                  </span>
                  <span>{shortDate(due)}</span>
                </div>
              </div>
            ) : (
              <p className="calp-timeline-empty">
                開始日と締切日を両方設定すると、経過タイムラインが表示されます。
              </p>
            )}
          </section>

          <section className="calp-panel calp-controls" aria-label="スケジュール設定">
            <div className="calp-field">
              <span className="calp-label">
                クイック設定
                <span className="calp-label-aside">
                  {mode === "due" ? "締切日に適用" : "開始日に適用"}
                </span>
              </span>
              <div className="calp-chips">
                {presets.map((preset) => {
                  const ymd = toYmd(preset.date);
                  return (
                    <button
                      key={preset.label}
                      type="button"
                      className="calp-chip"
                      aria-pressed={targetYmd === ymd}
                      title={longDate(preset.date)}
                      onClick={() => setDate(mode, ymd)}
                    >
                      {preset.label}
                    </button>
                  );
                })}
                <button
                  type="button"
                  className="calp-chip is-clear"
                  onClick={clearAll}
                  disabled={!startYmd && !dueYmd}
                  title="開始日・締切日・時刻をすべて解除"
                >
                  <X size={12} aria-hidden="true" />
                  クリア
                </button>
              </div>
            </div>

            <div className="calp-field-row">
              <div className="calp-field">
                <label className="calp-label" htmlFor={`${idBase}-start`}>
                  開始日
                </label>
                <input
                  id={`${idBase}-start`}
                  type="date"
                  className="calp-input"
                  value={startYmd}
                  max={dueYmd || undefined}
                  onFocus={() => setMode("start")}
                  onChange={(e) => setDate("start", e.target.value)}
                />
              </div>
              <div className="calp-field">
                <label className="calp-label" htmlFor={`${idBase}-due`}>
                  締切日
                </label>
                <input
                  id={`${idBase}-due`}
                  type="date"
                  className="calp-input"
                  value={dueYmd}
                  onFocus={() => setMode("due")}
                  onChange={(e) => setDate("due", e.target.value)}
                />
              </div>
            </div>

            <div className="calp-field">
              <label className="calp-label" htmlFor={`${idBase}-time`}>
                <Clock size={12} aria-hidden="true" />
                締切時刻
                <span className="calp-label-aside">任意</span>
              </label>
              <div className="calp-time-row">
                <input
                  id={`${idBase}-time`}
                  type="time"
                  className="calp-input calp-input-time"
                  value={dueTime}
                  disabled={!dueYmd}
                  onChange={(e) => {
                    const value = readTime(e.target.value);
                    updatePayload((prev) => applyTime(prev, value));
                  }}
                />
                <div className="calp-chips">
                  {TIME_PRESETS.map((time) => (
                    <button
                      key={time}
                      type="button"
                      className="calp-chip"
                      aria-pressed={dueTime === time}
                      disabled={!dueYmd}
                      onClick={() => updatePayload((prev) => applyTime(prev, time))}
                    >
                      {time}
                    </button>
                  ))}
                  <button
                    type="button"
                    className="calp-chip"
                    aria-pressed={Boolean(dueYmd) && !dueTime}
                    disabled={!dueYmd}
                    onClick={() => updatePayload((prev) => applyTime(prev, ""))}
                  >
                    終日
                  </button>
                </div>
              </div>
            </div>

            <div className="calp-field">
              <span className="calp-label" id={`${idBase}-priority`}>
                <Flag size={12} aria-hidden="true" />
                優先度
                <span className="calp-label-aside">任意</span>
              </span>
              <div className="calp-priority" role="group" aria-labelledby={`${idBase}-priority`}>
                {PRIORITIES.map((item) => {
                  const active = priority === item.value;
                  return (
                    <button
                      key={item.value}
                      type="button"
                      className="calp-priority-btn"
                      data-priority={item.value}
                      aria-pressed={active}
                      title={active ? `${item.value} (クリックで解除)` : item.value}
                      onClick={() =>
                        updatePayload((prev) =>
                          applyPriority(prev, active ? undefined : item.value),
                        )
                      }
                    >
                      <span
                        className="calp-priority-dot"
                        data-priority={item.value}
                        aria-hidden="true"
                      />
                      {item.label}
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="calp-field">
              <label className="calp-label" htmlFor={`${idBase}-notes`}>
                <StickyNote size={12} aria-hidden="true" />
                マイルストーン・メモ
              </label>
              <textarea
                id={`${idBase}-notes`}
                className="calp-input calp-notes"
                rows={4}
                placeholder="例: 12/10 レビュー依頼 → 12/12 18:00 リリース"
                value={notes}
                onChange={(e) => {
                  const value = e.target.value;
                  updatePayload((prev) => ({ ...prev, notes: value }));
                }}
              />
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Plugin                                                             */
/* ------------------------------------------------------------------ */

export const CalendarPlugin: CardPlugin<CalendarPayload> = {
  type: "calendar",
  label: "Calendar / 締切",
  description: "開始日・締切日・優先度を月カレンダーと進捗タイムラインで管理",
  defaultPayload: () => ({ start_date: "", due_date: "", notes: "" }),
  BoardPreview: CalendarPreview,
  DetailView: CalendarDetail,
};
