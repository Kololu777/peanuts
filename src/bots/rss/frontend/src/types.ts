export type SourceType = "feed" | "cloud_watch";

export interface TagCount {
  tag: string;
  count: number;
}

export interface SourceInfo {
  name: string;
  type: SourceType;
  provider: string;
  enabled: boolean;
  tags: string[];
  url: string | null;
  targets: string[];
  topic: string | null;
  github_repo: string | null;
  output_file: string | null;
  icon_url: string | null;
  unread: number;
  pending_cloud_tasks: number;
  last_status: string | null;
  last_fetched_at: string | null;
  last_error: string | null;
}

export interface FeedItem {
  source_name: string;
  source_kind: string;
  item_key: string;
  external_id: string;
  title: string;
  url: string;
  summary: string;
  published_at: string | null;
  author: string | null;
  tags: string[];
  fetched_at: string;
  read_at: string | null;
  image_url: string | null;
  starred: boolean;
}

export interface SourcesResponse {
  total_unread: number;
  total_starred: number;
  tags: TagCount[];
  sources: SourceInfo[];
}

export interface ItemsResponse {
  count: number;
  total_unread: number;
  items: FeedItem[];
}

export interface FetchResultItem {
  source_name: string;
  source_type: SourceType;
  status: string;
  succeeded: boolean;
  new_count: number;
  total_parsed: number;
  filtered_out: number;
  task_id: string | null;
  pr_number: number | null;
  error: string | null;
  detail: string;
}

export interface CloudPromptResponse {
  source_name: string;
  provider: string | null;
  output_file: string | null;
  github_repo: string | null;
  prompt: string;
}
