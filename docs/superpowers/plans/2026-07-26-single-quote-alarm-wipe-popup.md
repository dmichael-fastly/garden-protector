# Single Quote Alarm Wipe Popup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Update the "delete all alarms" popup on the admin dashboard to display the garden name in single quotes instead of double quotes, and keep project documentation in sync.

**Architecture:** Modifies the JavaScript string formulation in `backend/src/alarms.html` to enclose the garden name in single quotes (`'`), and updates the feature highlight bullet in `README.md` to specify single quotes.

**Tech Stack:** Vanilla HTML/JavaScript, Markdown.

## Global Constraints
- Naming rules: The prompt must specifically wrap the garden name in single quotes, matching the requested `'garden-nam'` style (e.g. `'backyard'`).
- Documentation alignment: All related references in `README.md` must be updated concurrently.

---

### Task 1: Update Alarm Wipe Popup and Documentation

**Files:**
- Modify: `backend/src/alarms.html` (lines 318-322)
- Modify: `README.md` (line 22)

**Interfaces:**
- Consumes: None
- Produces: Updated user prompt message in the browser on the delete all alarms button click.

- [ ] **Step 1: Modify `backend/src/alarms.html` to use single quotes**
  
  Edit the string construction for the prompt message in `backend/src/alarms.html` to surround the garden name with single quotes (`'`) instead of double quotes (`"`).

  Change line 320:
  ```javascript
  const msg = "Type the garden name" + (confirmName ? " '" + confirmName + "'" : "") + " to delete ALL alarms:";
  ```

- [ ] **Step 2: Update `README.md` to match single quotes**

  Edit the feature list bullet in `README.md` at line 22 to describe single quotes instead of double quotes:

  ```markdown
  * **Dynamic Alarm Deletion Prompt:** When deleting all alarms in the admin dashboard, the confirmation dialog now clearly displays the exact garden name/identifier in single quotes (e.g., `Type the garden name 'backyard' to delete ALL alarms:`). This allows administrators to easily view and copy the identifier.
  ```

- [ ] **Step 3: Run local build/validation to ensure no syntax errors**

  Verify that the HTML and JavaScript files are structurally sound. We can also verify that the rust backend can compile properly (which bakes in `alarms.html`).
  
  Run command in `backend/`:
  `cargo check`

- [ ] **Step 4: Commit the changes**

  ```bash
  git add backend/src/alarms.html README.md docs/superpowers/specs/2026-07-26-single-quote-alarm-wipe-popup-design.md
  git commit -m "feat: change delete all alarms popup garden name quotes to single quotes"
  ```
