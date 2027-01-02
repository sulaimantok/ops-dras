export type UserRole = "admin" | "operator" | "viewer";

export interface SessionInfo {
  user: {
    id: number;
    username: string;
    display_name: string;
    role: UserRole;
    initials: string;
    avatar_tone: string;
  };
  csrf_token: string;
  version: string;
  default_backup_mode: "full" | "incremental" | "automatic";
}

export interface ClusterSummary {
  id: number;
  name: string;
  region: string;
  auth_method: string;
  verify_ssl: boolean;
}

export interface ClusterStatus {
  cluster_id: number;
  cluster_name: string;
  ok: boolean;
  status: "ok" | "error";
  volume_count: number;
  latency_ms?: number;
  error_code: string | null;
  error_summary: string | null;
  fetched_at_utc: string;
}

export interface VolumeItem {
  id: string;
  name: string;
  display_name: string;
  cluster_id: number;
  cluster_name: string;
  size_gib: number | null;
  status: string;
  bootable: boolean;
  backup_count: number;
  has_backup: boolean;
  last_succeeded_at: string | null;
  last_succeeded_iso: string | null;
  last_backup_id: string | null;
}

export interface VolumesResponse {
  items: VolumeItem[];
  total_volumes: number;
  page: number;
  per_page: number;
  total_pages: number;
  coverage_counts: {
    all: number;
    with_backup: number;
    without_backup: number;
  };
  available_states: string[];
  cluster_statuses: ClusterStatus[];
  total_clusters: number;
  responded_clusters: number;
  failed_clusters: number;
  partial: boolean;
  all_failed: boolean;
  fetched_at_utc: string;
  error: string | null;
}

export interface VolumeDetailResponse {
  cluster_id: number;
  cluster_name: string;
  volume_id: string;
  recovery_points: Array<{
    id: number;
    source_backup_id: string;
    finished_at_utc: string;
  }>;
  incident: {
    id: number;
    status: string;
    stage: string;
    is_unverified: boolean;
    state_class: "unknown" | "pending" | "failed";
    message: string;
  } | null;
}

export interface VolumeFilters {
  cluster_id: string;
  q: string;
  state: string;
  coverage: "all" | "with_backup" | "without_backup";
  bootable: "all" | "true" | "false";
  sort: "name_asc" | "name_desc" | "size_desc" | "size_asc" | "cluster_asc" | "last_backup_desc";
  page: number;
}
