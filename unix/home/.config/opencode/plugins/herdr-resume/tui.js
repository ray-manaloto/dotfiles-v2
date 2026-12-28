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
    let pending = false;
    const timer = setInterval(() => {
      if (pending) return;
      const { type, sessionID } = ui.router.current();
      if (type !== "session" || sessionID === last) return;
      const session = data.session.get(sessionID);
      if (!session || session.parentID) return;
      // Serialize writes. The next tick reads the latest selection, even after an error.
      pending = true;
      const hook = execFile(
        `${homedir()}/.local/bin/herdr-resume`,
        ["opencode"],
        { timeout: 5000 },
        (err) => {
          pending = false;
          last = err ? undefined : sessionID;
        },
      );
      hook.stdin?.on("error", () => {}).end(JSON.stringify({ session_id: sessionID }));
    }, 750);
    return () => clearInterval(timer);
  },
};
