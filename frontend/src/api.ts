import type {
  ClusterSummary,
  SessionInfo,
  VolumeDetailResponse,
  VolumeFilters,
  VolumesResponse,
} from "./types";

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(message: string, status: number, code: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function readJson<T>(resp: Response): Promise<T> {
  if (resp.status === 401) {
    throw new ApiError("Your session has expired. Sign in again.", 401, "session_expired");
  }
  let body: Record<string, unknown> | null = null;
  try {
    body = (await resp.json()) as Record<string, unknown>;
  } catch {
    throw new ApiError(`Unexpected response (HTTP ${resp.status}).`, resp.status, "invalid_json");
  }
  if (!resp.ok) {
    const code = typeof body?.error === "string" ? body.error : "request_failed";
    const detail = typeof body?.detail === "string" ? body.detail : code;
    throw new ApiError(detail, resp.status, code);
  }
  return body as T;
}

export async function fetchSession(): Promise<SessionInfo> {
  const resp = await fetch("/api/v1/session", { credentials: "same-origin", cache: "no-store" });
  return readJson<SessionInfo>(resp);
}

export async function fetchClusters(): Promise<ClusterSummary[]> {
  const resp = await fetch("/api/v1/clusters", { credentials: "same-origin", cache: "no-store" });
  const data = await readJson<{ clusters: ClusterSummary[] }>(resp);
  return data.clusters;
}

export async function fetchVolumes(filters: VolumeFilters, signal?: AbortSignal): Promise<VolumesResponse> {
  const params = new URLSearchParams();
  if (filters.cluster_id) params.set("cluster_id", filters.cluster_id);
  if (filters.q.trim()) params.set("q", filters.q.trim());
  if (filters.state !== "all") params.set("state", filters.state);
  if (filters.coverage !== "all") params.set("coverage", filters.coverage);
  if (filters.bootable !== "all") params.set("bootable", filters.bootable);
  if (filters.sort !== "name_asc") params.set("sort", filters.sort);
  if (filters.page > 1) params.set("page", String(filters.page));
  params.set("per_page", "15");
  const resp = await fetch(`/api/v1/volumes?${params.toString()}`, {
    credentials: "same-origin",
    cache: "no-store",
    signal,
  });
  return readJson<VolumesResponse>(resp);
}

export async function fetchVolumeDetail(
  clusterId: number,
  volumeId: string,
  signal?: AbortSignal,
): Promise<VolumeDetailResponse> {
  const resp = await fetch(
    `/api/v1/volumes/${clusterId}/${encodeURIComponent(volumeId)}/detail`,
    { credentials: "same-origin", cache: "no-store", signal },
  );
  return readJson<VolumeDetailResponse>(resp);
}

export async function queueVolumeBackup(
  csrfToken: string,
  payload: {
    cluster_id: number;
    volume_id: string;
    volume_name: string;
    backup_mode: "full" | "incremental" | "automatic";
  },
): Promise<{ task_id: number; created: boolean; message?: string }> {
  const resp = await fetch("/api/v1/volumes/backup", {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken,
    },
    body: JSON.stringify(payload),
  });
  return readJson<{ task_id: number; created: boolean; message?: string }>(resp);
}
