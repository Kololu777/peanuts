/** Exact TypeScript contracts mirroring `src/canban/backend/` schemas. */

export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonValue[] | { [key: string]: JsonValue };
export type JsonObject = Record<string, JsonValue>;

export type StageCategory = "backlog" | "waiting" | "active" | "done" | "cancelled";

export interface BoardConfig {
  id: string;
  title: string;
  card_prefix: string;
  allow_any_transition: boolean;
}

export interface StageConfig {
  id: string;
  label: string;
  category: StageCategory;
  color: string;
  wip_limit: number;
  transitions: string[];
  renamed_from: string[];
}

export interface StageStatus extends StageConfig {
  active_count: number;
}

export interface UIConfig {
  theme: "dark" | "light" | "system";
  code_theme: string;
  diff_mode: "split" | "unified";
  custom_plugin: string;
  detail_iframe_url: string;
}

export interface CanbanConfig {
  schema_version: number;
  board: BoardConfig;
  stages: StageConfig[];
  ui: UIConfig;
}

export interface CardRecord {
  id: string;
  key: string;
  stage_id: string;
  rank_key: string;
  archived: boolean;
  archived_at: string | null;
  envelope_rev: number;
  title: string;
  card_type: string;
  payload: JsonObject;
  content_rev: number;
  title_rev: number;
  payload_key_revs: Record<string, number>;
  created_at: string;
  updated_at: string;
}

export interface EventRecord {
  seq: number;
  type: string;
  op_id: string;
  card: CardRecord;
  created_at: string;
}

export interface BoardSnapshot {
  config: CanbanConfig;
  stages: StageStatus[];
  cards: CardRecord[];
  latest_seq: number;
}

export interface OpResponse {
  card: CardRecord;
  event: EventRecord | null;
  noop: boolean;
  deduplicated: boolean;
  latest_seq: number;
}

export type OpRequest =
  | {
      op: "create_card";
      op_id: string;
      title: string;
      stage_id?: string | null;
      card_type?: string;
      payload?: JsonObject;
      before_card_ref?: string | null;
      after_card_ref?: string | null;
    }
  | {
      op: "move_card";
      op_id: string;
      card_ref: string;
      expected_envelope_rev: number;
      target_stage_id: string;
      before_card_ref?: string | null;
      after_card_ref?: string | null;
    }
  | {
      op: "patch_content";
      op_id: string;
      card_ref: string;
      base_content_rev: number;
      title?: string | null;
      card_type?: string | null;
      set_keys?: JsonObject;
      unset_keys?: string[];
    }
  | {
      op: "archive_card";
      op_id: string;
      card_ref: string;
      expected_envelope_rev: number;
    }
  | {
      op: "unarchive_card";
      op_id: string;
      card_ref: string;
      expected_envelope_rev: number;
      target_stage_id?: string | null;
    };

export interface ErrorPayload {
  code: string;
  message: string;
  details: {
    current_card?: CardRecord;
    conflicting_keys?: string[];
    latest_seq?: number;
    stage_id?: string;
    active_count?: number;
    wip_limit?: number;
    [key: string]: unknown;
  };
}
