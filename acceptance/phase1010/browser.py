"""Exercise the actual review and upload pages inside the isolated runner."""

import base64
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


ROOT = "http://127.0.0.1:5173/PBHS_MEMO_CONVERTER/"
APP = ROOT + "teacher-app/"
REVIEW = ROOT + "phase7-5-review/"
WORK = Path(os.environ["MEMO_PHASE1010_WORK"])


def signin(page):
    account = json.loads((WORK / "teacher-session.json").read_bytes())
    page.goto(APP)
    page.get_by_label("Email").fill(account["email"])
    page.get_by_label("Password", exact=True).fill(account["password"])
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.get_by_role("button", name="Upload memo", exact=True).wait_for()


def setup_review(context):
    app = Path("docs/phase7-5-review")
    original = (app / "index.html").read_text(encoding="utf-8")
    source = re.sub(r"import \{createClient\} from '[^']+supabase-js[^']*';",
                    "const {createClient}=window.supabase;", original, count=1)
    source = source.replace('<script type="module">', '<script src="./supabase-isolated.js"></script>\n<script type="module">', 1)
    connection = os.environ["MEMO_PHASE1010_LOCAL_URL"]
    if connection != "http://127.0.0.1:54321":
        raise ValueError("Browser review requires the isolated application")
    source = re.sub(r"const sb=createClient\('[^']+','[^']+',", lambda _: (
        f"const sb=createClient({json.dumps(connection)},{json.dumps(os.environ['MEMO_PHASE1010_LOCAL_PUBLIC'])},"
    ), source, count=1)
    if ".supabase.co" in source:
        raise ValueError("Review still contains a production connection")

    def serve_review(route):
        name = urlparse(route.request.url).path.strip("/").split("/")[-1]
        if name in ("phase7-5-review", "index.html"):
            route.fulfill(body=source, content_type="text/html; charset=utf-8")
        elif name == "supabase-isolated.js":
            route.fulfill(path="web/node_modules/@supabase/supabase-js/dist/umd/supabase.js", content_type="text/javascript")
        elif name == "immutable-source-state.js":
            route.fulfill(path=app / name, content_type="text/javascript")
        else:
            route.abort()

    context.route(REVIEW + "**", serve_review)
    context.route(ROOT + "pbhs-design-tokens.css", lambda route: route.fulfill(
        path="docs/pbhs-design-tokens.css", content_type="text/css"
    ))


def upload(page):
    job = os.environ["MEMO_PHASE1010_JOB"]
    page.add_init_script(script="""(() => {
        const original = crypto.randomUUID.bind(crypto);
        crypto.randomUUID = () => /createAndDispatchJob/.test(new Error().stack || '') ? %s : original();
    })();""" % json.dumps(job))
    signin(page)
    print("Browser authenticated to the isolated Teacher App")
    page.get_by_role("button", name="Upload memo", exact=True).click()
    page.locator('input[type="file"]').set_input_files({"name": (WORK / "source-name.txt").read_text().strip(),
                                                       "mimeType": "application/pdf", "buffer": (WORK / "source.pdf").read_bytes()})
    for name, value in (("Subject", "mathematics"), ("Form", "3"), ("Assessment type", "examination"),
                        ("Term", "4"), ("Year", "2026"), ("Paper", "1"), ("Time allocation unit", "minutes")):
        page.get_by_label(re.compile(r"^" + name)).select_option(value)
    page.get_by_label("Time allocation value").fill("120")
    print("Browser selected required filing fields")
    with page.expect_response(lambda r: r.url.endswith("/functions/v1/dispatch-memo") and r.request.method == "POST") as event:
        page.get_by_role("button", name="Upload and convert").click()
    if not event.value.ok or event.value.json().get("job_id") != job:
        raise ValueError("Browser upload was not dispatched for the scoped job")
    page.screenshot(path=WORK / "browser-upload.png", animations="disabled")
    (WORK / "upload.json").write_text(json.dumps({"job_id": job, "authenticated": True, "browser": True}), encoding="utf-8")
    print("Browser uploaded and dispatched the isolated job")


def review(page):
    signin(page)
    print("Browser signed in to reopen the isolated job")
    page.get_by_role("button", name=re.compile(r"^My papers")).click()
    page.get_by_role("tab", name=re.compile(r"^Form 3")).click()
    page.get_by_role("button", name="Review", exact=True).first.click(timeout=12_000)
    print("Browser opened the isolated conversion")
    page.get_by_role("link", name="Review memo").click()
    print("Browser followed the normal review link")
    page.locator("#review").wait_for()
    card = page.locator("#decisionCard")
    if not card.is_visible():
        page.screenshot(path=WORK / "browser-review-no-decision.png", animations="disabled")
        return
    card.locator("h3").wait_for()
    queue_size = page.locator("#issueJump option").count()
    page.screenshot(path=WORK / "browser-review-desktop.png", animations="disabled", full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=WORK / "browser-review-mobile.png", animations="disabled", full_page=True)
    print("Browser displayed the source review queue on desktop and mobile")
    authorized = json.loads(base64.b64decode(os.environ["MEMO_PHASE1010_TEACHER_DECISIONS"], validate=True))
    recorded, interactions = [], {}
    for _ in range(max(12, queue_size * 2)):
        title = card.locator("h3").inner_text(timeout=5_000)
        qid = title.rsplit(" ", 1)[-1]
        if (qid not in authorized or qid in recorded or not re.search(authorized[qid].get("reason_pattern", "."),
                                                                    card.inner_text(), re.IGNORECASE)):
            next_review = page.locator("#nextReview")
            if not next_review.is_enabled() or len(recorded) == len(authorized):
                break
            page.locator("#advancedReview summary").click()
            next_review.click()
            page.wait_for_function("old => document.querySelector('#decisionCard h3')?.textContent !== old", arg=title)
            continue
        entry = authorized[qid]
        actions, entered = 0, 0
        if page.locator("#sourceFigureChoice").is_visible():
            if "figure_bounds" not in entry:
                break
            page.locator("#sourceFigureChoice").select_option("1")
            image = page.locator("#sourceFigureImage")
            image.wait_for()
            page.wait_for_function("() => document.querySelector('#sourceFigureImage')?.naturalWidth > 0")
            image.scroll_into_view_if_needed()
            box = image.bounding_box()
            left, top, right, bottom = entry["figure_bounds"]
            def coordinates(x, y):
                return box["x"] + x * box["width"] / 1000, box["y"] + y * box["height"] / 1000
            page.mouse.move(*coordinates(left, top))
            page.mouse.down()
            page.mouse.move(*coordinates(right, bottom), steps=5)
            page.mouse.up()
            page.locator(".selectedSourceFigure").wait_for()
            page.screenshot(path=WORK / f"browser-figure-{len(recorded)+1}.png", animations="disabled", full_page=True)
            actions += 2
        if entry.get("accept_suggestion"):
            submit = page.locator("#acceptDecision")
        else:
            page.locator("#editDecision").click()
            actions += 1
            if "solution_lines" in entry:
                working = "\n".join(entry["solution_lines"])
                page.locator("#contentSolution").fill(working)
                entered += len(working)
            if "mark_points" in entry or "marking_text" in entry:
                marks = entry.get("marking_text") or "\n".join(f"{mark['count']}{mark['code']} {mark['descriptor']}" for mark in entry["mark_points"])
                page.locator("#contentMarking").fill(marks)
                entered += len(marks)
            submit = page.locator("#submitContent")
        with page.expect_response(lambda r: r.url.endswith("/functions/v1/submit-correction") and r.request.method == "POST") as proposed:
            submit.click()
        if not proposed.value.ok:
            raise ValueError("The teacher correction could not be previewed")
        page.locator("#confirm").wait_for()
        page.screenshot(path=WORK / f"browser-preview-{len(recorded)+1}.png", animations="disabled", full_page=True)
        with page.expect_response(lambda r: r.url.endswith("/functions/v1/confirm-correction") and r.request.method == "POST") as confirmed:
            page.locator("#confirm").click()
        if not confirmed.value.ok or not confirmed.value.json().get("staged"):
            raise ValueError("The teacher correction was not durably confirmed")
        recorded.append(qid)
        interactions[qid] = {"actions": actions + 2, "characters_entered": entered}
        (WORK / "review.json").write_text(json.dumps({"queue_size": queue_size, "confirmed": recorded,
                                                       "interactions": interactions, "browser": True}), encoding="utf-8")
        page.wait_for_function("() => document.querySelector('#proposalPanel').classList.contains('hide')")
        if not card.is_visible():
            break
    if not recorded:
        return
    if page.locator("#applyBatch").is_visible():
        with page.expect_response(lambda r: r.url.endswith("/functions/v1/resume-correction") and r.request.method == "POST") as event:
            page.locator("#applyBatch").click()
        if not event.value.ok:
            raise ValueError("Browser recheck request was rejected")
        (WORK / "resume-ready").touch()
        print("Browser requested one recheck of the confirmed changes")


def download(page):
    signin(page)
    page.get_by_role("button", name=re.compile(r"^My papers")).click()
    page.get_by_role("button", name=re.compile(r"^Completed")).click()
    page.get_by_role("tab", name=re.compile(r"^Form 3")).click()
    page.locator(".paper-card .paper-card__action button").first.click()
    for label, format in (("Download Word", "docx"), ("Download PDF", "pdf")):
        with page.expect_download() as event:
            page.get_by_role("button", name=label, exact=True).click()
        event.value.save_as(WORK / f"browser-download.{format}")


if __name__ == "__main__":
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            context = browser.new_context(viewport={"width": 1360, "height": 920}, accept_downloads=True)
            setup_review(context)
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("response", lambda response: errors.append(f"{response.status} {urlparse(response.url).path}")
                    if not response.ok and response.status >= 400 else None)
            try:
                {"upload": upload, "review": review, "download": download}[sys.argv[1]](page)
            except Exception as error:
                technical = page.locator("#log").text_content(timeout=2_000) if page.locator("#log").count() else ""
                (WORK / "browser-diagnostic.json").write_text(
                    json.dumps({"error": str(error), "page_errors": errors, "url": page.url, "technical_log": technical}),
                    encoding="utf-8",
                )
                page.screenshot(path=WORK / f"browser-{sys.argv[1]}-failure.png", animations="disabled")
                raise
    except Exception as error:
        print(f"Isolated browser {sys.argv[1]} stopped ({type(error).__name__})")
        raise SystemExit(1) from None
