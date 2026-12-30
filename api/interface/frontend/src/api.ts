import type { AvailabilityRow, Catalog, QueryForm, QueryJob, QueryResult, ServiceStatus } from "./types";

async function responseJson<T>(response: Response): Promise<T> {
  const body = await response.json();
  if (!response.ok) {
    const detail = body.detail;
    if (typeof detail === "string") throw new Error(detail);
    if (Array.isArray(detail)) {
      throw new Error(detail.map((item) => item.msg).join("; "));
    }
    throw new Error(`Request failed with status ${response.status}`);
  }
  return body as T;
}

export async function fetchCatalog(): Promise<Catalog> {
  return responseJson<Catalog>(await fetch("/api/catalog"));
}

export async function fetchAvailability(): Promise<AvailabilityRow[]> {
  const body = await responseJson<{ rows: AvailabilityRow[] }>(
    await fetch("/api/availability"),
  );
  return body.rows;
}

export async function fetchServiceStatus(): Promise<ServiceStatus> {
  return responseJson<ServiceStatus>(await fetch("/api/v1/status"));
}

async function submit<T>(route: string, form: QueryForm, local_only: boolean): Promise<T> {
  const isFilter = form.function === "find-time" || form.function === "find-area";
  const payload = {
    ...form,
    repository: form.repository || null,
    dataset: form.dataset || null,
    predicate: isFilter ? form.predicate : null,
    filter_value: isFilter && form.filter_value !== "" ? Number(form.filter_value) : null,
  };
  return responseJson<T>(
    await fetch("/api/v1/" + route, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Polaris-Client": "interface",
      },
      body: JSON.stringify({ query: payload, outputs: ["plot-json", "netcdf"], local_only }),
    }),
  );
}

type Match = Pick<QueryForm, "repository" | "dataset" | "additional_parameters">;

export async function runQuery(form: QueryForm, onProgress: (message: string) => void) {
  if (form.dataset) return runJob(form, onProgress, false);

  // Keep each dataset's native grid, coverage checks, queue limits and download URL.
  const matches = await submit<Match[]>("matches", form, true);
  const results: QueryResult[] = [];
  const warnings: string[] = [];
  for (const [i, match] of matches.entries()) {
    const report = (message: string) => onProgress(`Dataset ${i + 1} of ${matches.length}. ${message}`);
    try {
      const { result } = await runJob({ ...form, ...match }, report, true);
      results.push(result);
      if (result.groups.length) {
        warnings.push(...result.warnings.map((warning) => `${match.dataset} — ${warning}`));
      }
    } catch (error) {
      warnings.push(`${match.dataset} — ${error instanceof Error ? error.message : String(error)}`);
    }
  }
  if (!results.length && warnings.length) throw new Error(warnings.join(" "));
  const result: QueryResult = {
    query_id: results.map((r) => r.query_id).join("-"),
    function: form.function,
    warnings,
    unmatched_miss_count: results.reduce((sum, r) => sum + r.unmatched_miss_count, 0),
    groups: results.flatMap((r) => r.groups),
  };
  return { result, downloaded: false };
}

async function runJob(form: QueryForm, onProgress: (message: string) => void, localOnly: boolean) {
  let downloaded = false;
  const created = await submit<QueryJob>("jobs", form, localOnly);
  const report = (job: QueryJob) => {
    if (job.status === "queued") {
      const count = job.jobs_ahead ?? 0;
      onProgress(count > 0
        ? `${count} job${count === 1 ? "" : "s"} ahead of yours.`
        : "Your query is next in the queue.");
    } else if (job.status === "running") {
      onProgress("Your query is running.");
    }
  };
  report(created);
  for (;;) {
    const job = await responseJson<QueryJob>(await fetch(created.status_url));
    report(job);
    if (job.status === "awaiting_approval" && job.proposal) {
      const p = job.proposal;
      const details = [
        p.message, p.missing + " missing positions or intervals",
        "Estimated transfer " + p.download_bytes.toLocaleString() + " bytes",
        "Estimated storage " + p.storage_bytes.toLocaleString() + " bytes",
        ...p.review,
      ].join("\n");
      const accept = !localOnly && !p.unavailable_reason && p.records.length > 0 && window.confirm(details);
      downloaded = accept;
      const estimate = !localOnly && !accept && window.confirm(
        (p.unavailable_reason ?? "Download declined.") + "\nUse labelled coarse estimates where available? Cancel for available results only."
      );
      await responseJson<QueryJob>(await fetch(created.status_url + "/decision", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ proposal_id: p.id, decision: accept ? "download" : estimate ? "estimate" : "decline" }),
      }));
      continue;
    }
    if (job.status === "completed" && job.result) return { result: job.result, downloaded };
    if (job.status === "failed" || job.status === "cancelled" || job.status === "expired") {
      throw new Error(job.error?.message ?? `Query job ${job.status}`);
    }
    await new Promise((resolve) => window.setTimeout(resolve, 350));
  }
}
