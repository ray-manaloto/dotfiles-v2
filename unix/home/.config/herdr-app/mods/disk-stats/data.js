export const TARGETS = ["mac", "pc", "vm"];
const MAC_DATA = "/System/Volumes/Data";
const CACHE_NAMES = { tart_caches: "Tart", mise_cache: "mise", uv_cache: "uv", npm_cache: "npm" };

export function dockerBytes(value) {
  const match = /^(\d+(?:\.\d+)?)\s*([kmgtpe]?)B(?:\s|$)/i.exec(value);
  return match ? Number(match[1]) * 1000 ** " kmgtpe".indexOf(match[2].toLowerCase() || " ") : -1;
}

function parseDocker(output) {
  if (!output?.trim()) return null;
  try {
    const rows = output
      .trim()
      .split("\n")
      .flatMap((line) => JSON.parse(line));
    if (!rows.every((row) => row.Type && row.Size && row.Reclaimable)) return null;
    return rows.map((row) => ({ source: row.Type, size: row.Size, reclaimable: row.Reclaimable }));
  } catch {
    return null;
  }
}

function parseDf(output, path, limits) {
  const row = output?.trim().split("\n").pop()?.trim().split(/\s+/);
  if (!row || !/^\d+%$/.test(row[4]) || ![row[2], row[3]].every((s) => /^\d+$/.test(s)))
    return null;
  const percent = Number(row[4].slice(0, -1));
  if (percent > 100) return null;
  return {
    path,
    used: Number(row[2]) * 1024,
    free: Number(row[3]) * 1024,
    percent,
    level: percent >= limits.fail ? "fail" : percent >= limits.warn ? "warn" : "ok",
  };
}

// Commands and targets come exclusively from the dashboard, never from task output.
async function output(exec, command, args, options = {}) {
  try {
    const result = await exec(command, args, { timeout: 45000, ...options });
    return result.code === 0 ? result.stdout : null;
  } catch {
    return null;
  }
}

export async function discover(exec, read, home) {
  const config = home + "/.config/mise";
  const root = (await output(exec, "git", ["-C", config, "rev-parse", "--show-toplevel"]))?.trim();
  const exists = async (path) => (await read(path).catch(() => null)) != null;
  const limits = { warn: 85, fail: 95 };
  try {
    const { retention } = JSON.parse(await read(config + "/assets/fleet-registry.json"));
    if (
      retention.disk_warn_percent >= 0 &&
      retention.disk_warn_percent < retention.disk_fail_percent &&
      retention.disk_fail_percent <= 100
    ) {
      limits.warn = retention.disk_warn_percent;
      limits.fail = retention.disk_fail_percent;
    }
  } catch {
    // Basic installations predate the registry.
  }
  return {
    root,
    limits,
    mise: home + "/.local/bin/mise",
    status: !!root && (await exists(root + "/tasks/fleet/status")),
    reclaim: !!root && (await exists(config + "/tasks/host/reclaim")),
  };
}

async function fleet(exec, config, task, target) {
  try {
    // A nonzero exit can carry a valid partial envelope, including disk pressure.
    const result = await exec(config.mise, ["run", task, "--target", target, "--json"], {
      cwd: config.root,
      timeout: 120000,
    });
    return JSON.parse(result.stdout.trim());
  } catch {
    return null;
  }
}

async function basic(exec, target, limits) {
  const path = target === "pc" ? "/" : MAC_DATA;
  const ssh = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "pc"];
  let volume, docker;
  if (target === "pc") {
    volume = output(exec, "ssh", [...ssh, "df", "-Pk", path]);
    docker = output(exec, "ssh", [...ssh, "docker", "system", "df", "--format", "json"]);
  } else if (target === "vm") {
    volume = output(exec, "tart", ["exec", "dotfiles-v2-macos", "df", "-Pk", path]);
  } else {
    volume = output(exec, "df", ["-Pk", path]);
    docker = output(exec, "docker", [
      "--context",
      "desktop-linux",
      "system",
      "df",
      "--format",
      "json",
    ]);
  }
  const [df, rows] = await Promise.all([volume, docker]);
  return { mode: "basic", disk: parseDf(df, path, limits), docker: parseDocker(rows) };
}

export async function collect(exec, config, target) {
  const [status, plan] = await Promise.all([
    config.status ? fleet(exec, config, "fleet:status", target) : null,
    config.reclaim ? fleet(exec, config, "host:reclaim", target) : null,
  ]);
  const report = status?.targets?.find((r) => r.target === target);
  let sample;
  if (report) {
    const d = report.disk;
    sample = {
      mode: "fleet",
      disk: d && {
        path: d.path,
        used: d.total_bytes - d.free_bytes,
        free: d.free_bytes,
        percent: d.used_percent,
        level: d.level,
      },
      docker: report.reclaimable,
    };
    if (!report.reachable || status.errors?.some((e) => e.code !== "ERR_DISK_PRESSURE")) {
      sample.notice = "Fleet status incomplete";
    }
  } else {
    sample = await basic(exec, target, config.limits);
    sample.notice = config.status ? "Fleet status unavailable" : "Fleet tools not installed";
  }
  sample.docker?.sort((a, b) => dockerBytes(b.size) - dockerBytes(a.size));
  const actions = plan?.reports?.find((r) => r.target === target && r.apply === false)?.actions;
  sample.caches = Object.entries(CACHE_NAMES)
    .filter(([key]) => key !== "tart_caches" || target === "mac")
    .map(([key, name]) => {
      const action = actions?.find((a) => a.source === key);
      return { name, status: action?.status ?? "unreported", note: action?.note };
    });
  return sample;
}
