"""Browser end-to-end test of the recruiter dashboard (needs the stack running).

Run (from the hirevoice folder, stack up via docker compose):
  docker run --rm --network hirevoice_default -v "$PWD/scripts:/out" -w /out
      mcr.microsoft.com/playwright/python:v1.49.0-noble
      sh -c "pip install -q playwright==1.49.0 && python e2e_dashboard.py"
  (one command; shown on three lines)
Screenshots are written next to the script. Registers a new organization each run
(the register rate limit is 5/hour per IP)."""
import os
import sys
import uuid

from playwright.sync_api import expect, sync_playwright

BASE = os.environ.get("BASE", "http://api:8000")
OUT = os.environ.get("OUT", "/out")
problems: list[str] = []


def shot(page, name):
    page.screenshot(path=f"{OUT}/{name}.png", full_page=True)


with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
    page = ctx.new_page()
    page.on("console", lambda m: problems.append(f"console {m.type}: {m.text}") if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
    expect.set_options(timeout=10000)

    # 1. Register an organization
    page.goto(f"{BASE}/")
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
    shot(page, "01-login")
    page.get_by_role("link", name="Create your organization").click()
    slug = f"e2e-{uuid.uuid4().hex[:8]}"
    page.get_by_label("Organization name").fill("E2E Talent " + slug)
    page.get_by_label("Short ID").fill(slug)
    page.get_by_label("Your name").fill("Hema HR")
    page.get_by_label("Work email").fill(f"{slug}@example.com")
    page.get_by_label("Password").fill("e2e-password-123")
    page.get_by_role("button", name="Create organization").click()
    expect(page.get_by_role("heading", name="Campaigns")).to_be_visible()
    expect(page.locator("#banner")).to_contain_text("Demo mode")
    shot(page, "02-campaigns-empty")

    # 2. Create + launch a campaign through the form
    page.get_by_role("link", name="+ New campaign").first.click()
    page.get_by_label("Campaign name").fill("Backend Engineer – Pune")
    page.get_by_label("Company name").fill("Acme Payments")
    page.get_by_label("About the company").fill("Acme builds UPI payment infrastructure for banks.")
    page.get_by_label("Job title").fill("Backend Engineer (Python)")
    page.get_by_label("Location").fill("Pune, hybrid")
    page.get_by_label("Job description").fill("Build FastAPI services for payment processing.")
    page.get_by_label("Salary / stipend").fill("INR 12-18 LPA")
    page.get_by_label("Required skills").fill("Python, PostgreSQL")
    page.get_by_label("Call from").fill("00:00")
    page.get_by_label("Call until").fill("23:59")
    page.get_by_role("button", name="+ Add question").click()
    page.locator(".qrow").last.locator("textarea").first.fill("Which notice period best describes you?")
    page.locator(".qrow").last.locator("select").first.select_option("choice")
    page.locator(".qrow").last.get_by_placeholder("Immediate, 15 days, 30 days, 60+ days").fill("Immediate, 30 days, 60+ days")
    # Options field appears only for "Pick one option" questions
    expect(page.locator(".qrow").first.get_by_placeholder("Immediate, 15 days, 30 days, 60+ days")).to_be_hidden()
    shot(page, "03-new-campaign")
    page.get_by_role("button", name="Save and launch").click()
    expect(page.get_by_role("heading", name="Upload candidates")).to_be_visible()
    expect(page.locator(".page-head .pill")).to_have_text("Active")

    # 3. Upload candidates CSV
    csv = ("full_name,phone_number,email,consent_calling\n"
           "Asha Rao,9811100001,asha@example.com,yes\n"
           "Bharat Jain,+91 98111 00002,,yes\n"
           "Chitra Das,9811100003,,no\n"
           "Bad Number,12345,,yes\n")
    page.locator("#csv-file").set_input_files(files=[{"name": "candidates.csv", "mimeType": "text/csv", "buffer": csv.encode()}])
    expect(page.locator(".notice").first).to_contain_text("3 added to this campaign")
    expect(page.get_by_role("cell", name="phone number must include a country code or be a 10-digit national number")).to_be_visible()
    expect(page.get_by_role("cell", name="Asha Rao")).to_be_visible()
    shot(page, "04-candidates-uploaded")

    # Template download works
    with page.expect_download() as dl:
        page.get_by_role("link", name="Download CSV template").click()
    assert dl.value.suggested_filename == "hirevoice-candidates-template.csv"

    # 4. Add interview slots
    page.get_by_role("link", name="Interview slots").click()
    page.get_by_label("Start times").fill("10:30, 15:00")
    page.get_by_label("Interviewer").fill("Priya Raman")
    page.get_by_role("button", name="Add slots").click()
    expect(page.get_by_text("interview slots added")).to_be_visible()
    expect(page.get_by_role("cell", name="Priya Raman").first).to_be_visible()
    shot(page, "05-slots")

    # 5. Start calling (the HR action)
    page.get_by_role("button", name="Start calling").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Ready to call")
    expect(dialog.locator("dd strong")).to_have_text("2")
    shot(page, "06-start-calling-confirm")
    dialog.get_by_role("button", name="Start calling").click()
    result = page.get_by_role("dialog", name="Calling started")
    expect(result).to_contain_text("2 calls started")
    expect(result).to_contain_text("Chitra Das")
    shot(page, "07-calling-started")
    result.get_by_role("button", name="Done").click()

    # Candidate list reflects the calls; no-consent row has a disabled Call button
    page.get_by_role("link", name="Candidates").click()
    row = page.get_by_role("row").filter(has_text="Chitra Das")
    expect(row.get_by_role("button", name="Call")).to_be_disabled()
    expect(page.get_by_role("row").filter(has_text="Asha Rao")).to_contain_text("In progress")
    shot(page, "08-candidates-after")

    # 6. Calls tab -> call detail
    page.get_by_role("link", name="Calls", exact=True).click()
    expect(page.get_by_role("cell", name="Asha Rao")).to_be_visible()
    page.get_by_role("row").filter(has_text="Asha Rao").click()
    expect(page.get_by_role("heading", name="Asha Rao")).to_be_visible()
    expect(page.get_by_text("Dialing the candidate")).to_be_visible()
    shot(page, "09-call-detail")

    # Overview analytics + team page
    page.go_back()
    page.go_back()
    page.get_by_role("link", name="Overview").click()
    expect(page.locator(".tile").filter(has_text="Calls made")).to_contain_text("2")
    shot(page, "10-overview")
    page.get_by_role("link", name="Team").click()
    expect(page.get_by_role("cell", name="Hema HR")).to_be_visible()

    # Mobile layout sanity: no horizontal page scroll
    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_role("link", name="Campaigns").click()
    page.get_by_role("row").filter(has_text="Backend Engineer").click()
    page.get_by_role("link", name="Candidates").click()
    expect(page.get_by_role("cell", name="Asha Rao")).to_be_visible()
    overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
    if overflow:
        problems.append("mobile: page scrolls horizontally")
    shot(page, "11-mobile")

    # Sign out returns to login
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
    browser.close()

if problems:
    print("PROBLEMS:\n" + "\n".join(problems))
    sys.exit(1)
print("E2E OK: register -> create+launch campaign -> CSV upload -> slots -> start calling -> call detail -> team -> sign out")
