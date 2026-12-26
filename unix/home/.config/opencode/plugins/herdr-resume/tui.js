// Retire when OpenCode reports the selected root session and launch flags over OSC 7577.
import { execFile } from "node:child_process";
import { homedir } from "node:os";
import process from "node:process";
import { clearInterval, setInterval } from "node:timers";

export default {
  id: "herdr-resume",
  setup({ data, ui }) {
    if (!process.env.HC_TERMINAL_ID) return;
    let last;
    const timer = setInterval(() => {
      const route = ui.router.current();
      if (route.type !== "session" || route.sessionID === last) return;
      const session = data.session.get(route.sessionID);
      if (!session || session.parentID) return;
      last = route.sessionID;
      const hook = execFile(
        `${homedir()}/.local/bin/herdr-resume`,
        ["opencode"],
        { timeout: 5000 },
        (err) => {
          if (err) last = undefined;
        },
      );
      hook.stdin
        ?.on("error", () => {})
        .end(JSON.stringify({ session_id: last, cwd: process.cwd() }));
    }, 750);
    return () => clearInterval(timer);
  },
};
