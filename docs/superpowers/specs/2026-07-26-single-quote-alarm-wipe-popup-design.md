# Design Spec: Single Quote Garden Name in Alarm Wipe Popup

## 1. Problem Statement
The "delete all alarms" popup on the admin dashboard currently displays the garden name in double quotes (e.g., `"backyard"`). The goal is to change the quotes around the garden name in the confirmation message to single quotes (e.g., `'backyard'`), conforming to the user's preference of `'garden-nam'`.

## 2. Proposed Changes

### A. Frontend Javascript (`backend/src/alarms.html`)
Update the popup construction string logic to use single quotes instead of double quotes around the `confirmName` variable when building the message `msg`:

```javascript
// Before
const msg = "Type the garden name" + (confirmName ? ' "' + confirmName + '"' : "") + " to delete ALL alarms:";

// After
const msg = "Type the garden name" + (confirmName ? " '" + confirmName + "'" : "") + " to delete ALL alarms:";
```

### B. Project Documentation (`README.md`)
Update the description of the "Dynamic Alarm Deletion Prompt" feature to specify single quotes instead of double quotes, ensuring the documentation stays perfectly consistent with the implementation:

```markdown
// Before
* **Dynamic Alarm Deletion Prompt:** When deleting all alarms in the admin dashboard, the confirmation dialog now clearly displays the exact garden name/identifier in double quotes (e.g., `Type the garden name \"backyard\" to delete ALL alarms:`). This allows administrators to easily view and copy the identifier.

// After
* **Dynamic Alarm Deletion Prompt:** When deleting all alarms in the admin dashboard, the confirmation dialog now clearly displays the exact garden name/identifier in single quotes (e.g., `Type the garden name 'backyard' to delete ALL alarms:`). This allows administrators to easily view and copy the identifier.
```

## 3. Verification Plan
- Verify that `backend/src/alarms.html` builds correctly (by checking if the Fastly backend builds/compiles without errors).
- Perform code review on the changed files to ensure no syntax errors were introduced and that single quotes are correctly applied.
- Run the portal unit/integration tests to ensure no regressions were introduced.
