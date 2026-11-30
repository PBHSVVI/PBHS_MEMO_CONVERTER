"""Set up the qualification copy without changing any deployed Edge Function."""

from pathlib import Path
import shutil
import sys


def prepare(target):
    target.mkdir()
    shutil.copytree("supabase", target / "supabase", ignore=shutil.ignore_patterns(".temp"))
    config = target / "supabase/config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        'project_id = "pbhs-gde-memo-builder"', 'project_id = "pbhs-memo-qualification"', 1), encoding="utf-8")
    # The isolated Edge Functions still validate access, claim the same durable
    # state and produce their normal audit events. Only the external Actions
    # transport is handed to the ordinary worker in this runner.
    for function in ("dispatch-memo", "resume-correction", "confirm-correction"):
        file = target / "supabase/functions" / function / "index.ts"
        text = file.read_text(encoding="utf-8")
        anchor = "await fetch(\n"
        if text.count(anchor) != 1 or "/actions/workflows/process-memo.yml/dispatches" not in text:
            raise ValueError("The expected worker dispatch boundary moved")
        file.write_text(text.replace(anchor, "await isolatedDispatch(\n"), encoding="utf-8")
        with file.open("a", encoding="utf-8") as output:
            output.write('''
async function isolatedDispatch(url: string, options: RequestInit) {
  const expected = "https://api.github.com/repos/PBHSVVI/PBHS_MEMO_CONVERTER/actions/workflows/process-memo.yml/dispatches";
  const body = JSON.parse(String(options.body));
  if (url !== expected || body.ref !== "isolated-phase1010" || body.inputs?.job_id !== Deno.env.get("MEMO_PHASE1010_JOB")) {
    return new Response(null, {status: 403});
  }
  return new Response(null, {status: 204});
}
''')


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
