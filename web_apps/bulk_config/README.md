<img width="1740" height="832" alt="image" src="https://github.com/user-attachments/assets/6b472f18-8d8f-486b-847e-fe6ec15f9c52" />

# Bulk Config

Push a per-router device config to many routers at once. Build the list of routers in a
spreadsheet-style table, paste the config JSON from NCM, swap the values that differ per
router for `{{column}}` placeholders, and click one button.

## Run it

```bash
source .venv/bin/activate && python3 -u web_apps/bulk_config/serve.py
```

Open <http://localhost:8110>. Credentials come from the environment, a `.env` file, or the
Settings panel (gear icon): `X_CP_API_ID`, `X_CP_API_KEY`, `X_ECM_API_ID`, `X_ECM_API_KEY`.
No v3 token is needed.

The app binds `127.0.0.1` and has no authentication. Do not expose it on a network.

## Step by step: from an NCM export to a push

You need two things: a CSV with one row per router, and the config JSON for one router. The app
merges them, so each router gets its own values.

### 1. Export your devices from NCM

In NCM, open the **Devices** view (the device list), narrow it to the routers you want to
configure, and export it to CSV. Column names in the export are whatever NCM calls them. Make sure the export includes the **ID** column. Include **MAC** or **Serial
number** too if you would rather match routers by those.

### 2. Trim the CSV to the identifier columns

Open the CSV in Excel, or load it into the app (step 4) and use the table's **Delete column**
button. Delete every column except the ones that identify the router:

- the router **ID** (the simplest and most reliable match), **or**
- the **MAC address**, **or**
- the **serial number**.

Optionally keep a name column (`name`, `hostname`, `site` or `system_id`). The app shows it next
to each router in the results so you can tell rows apart. MAC addresses can be in any common
format (`aa:bb:cc:dd:ee:ff`, `AA-BB-...`, or no separators). Serial numbers are matched in
upper case.

Only keep the routers you mean to change. The Push button shows the count before anything is sent.

### 3. Add a column for each value that differs per router

Add one column for every setting that is different from router to router, with a header you
choose, and fill in each row. For example:

| id | name | lan_ip | ssid | wifi_password |
|----|------|--------|------|---------------|
| 1234567 | Store-101 | 192.168.101.1 | Store101-Guest | (that site's password) |
| 1234568 | Store-102 | 192.168.102.1 | Store102-Guest | (that site's password) |

Fill the columns in Excel and paste, or type straight into the app's table. Pasting a block copied
from Excel or Sheets into any cell fills the grid. The header names are yours; you will refer to
them in the next steps.

### 4. Load the CSV into the app

Click **Open CSV...** (or drop the file on the left editor, or paste). Under **Match routers by**,
pick **Router ID**, **MAC address** or **Serial number**, then pick the column that holds it. The
app guesses the column from common header names, so the dropdown is usually already right.

### 5. Copy the config JSON from NCM

Open **one** router in NCM, choose its device-level **Edit Config**, and set the values you want,
typing in that router's own values. Click **View Pending Changes**, copy the JSON, and paste it
into the right-hand editor. Close the NCM screen without saving unless you also want that router
changed. Change only the settings you want pushed, since the app sends what is in this JSON.

### 6. Swap the per-router values for placeholders

In the right editor, replace each value that differs per router with `{{column}}`, using your CSV
header. Click a column chip above the CSV to insert one at the cursor. For example, the JSON NCM
gave you:

```json
[
  {
    "system": { "system_id": "Store-101" },
    "lan": {
      "00000000-0d93-319d-8220-4a1fb0372b51": {
        "_id_": "00000000-0d93-319d-8220-4a1fb0372b51",
        "ip_address": "192.168.101.1"
      }
    },
    "wlan": { "radio": { "0": { "bss": { "0": {
      "ssid": "Store101-Guest",
      "wpapsk": "that-site-password"
    } } } } }
  },
  []
]
```

becomes:

```json
[
  {
    "system": { "system_id": "{{name}}" },
    "lan": {
      "00000000-0d93-319d-8220-4a1fb0372b51": {
        "_id_": "00000000-0d93-319d-8220-4a1fb0372b51",
        "ip_address": "{{lan_ip}}"
      }
    },
    "wlan": { "radio": { "0": { "bss": { "0": {
      "ssid": "{{ssid}}",
      "wpapsk": "{{wifi_password}}"
    } } } } }
  },
  []
]
```

Leave everything that is the same for every router as it is. See [Placeholders](#placeholders) for
numbers, true/false and text built from several columns.

### 7. Check before you push

- The status line under the JSON editor should say **Valid JSON** and list the columns it uses.
  A column named in the JSON but missing from the CSV is reported there.
- Switch the right editor to **Preview** and pick a row to see the exact JSON that router will get.
- Rows that cannot be pushed (bad ID, an empty cell, a duplicate router) are red in the table.
  Hover the row number for the reason. They are skipped, not sent.

### 8. Push

Click **Push to N routers** and confirm. Eight routers are configured at a time. Watch progress and
per-router results below, and use the **Log** tab (or **Download log**) for the record. If some
routers failed, fix the cause (the log and the Details column say why) and click **Retry failed**.

NCM accepting the change (HTTP 202) shows as success. Each router applies it at its next sync.
The CSV can contain passwords, so delete the file when you are done.

## The screen, left to right

1. **Left, Routers (CSV).** One row per router. The first row holds column names. Use the
   **Table** view like a spreadsheet (type, Enter/Tab/arrows, paste a block from Excel or
   Sheets, add and delete rows and columns, Undo), or switch to **Text** for the raw CSV.
   You can also open a file or drop one on the editor.
2. **Right, Config (JSON).** In NCM open a device, choose **Edit Config**, make your changes,
   click **View Pending Changes**, copy the JSON and paste it here. Replace per-router values
   with placeholders. Click a column chip to insert one. The **Preview** tab shows the exact
   JSON that will be sent for any row.
3. **Match routers by** router ID, MAC address or serial number, and pick the CSV column.
4. **Push to NCM.** Progress, per-router results and a live log appear below. **Retry failed**
   re-sends only the routers that failed, matched by router (not row number), so it stays correct
   after you edit rows. It counts only failed routers that are still in the CSV now loaded, and it
   hides itself when there are none.

Rows with a problem (bad identifier, empty cell, duplicate router, value that does not fit its
type) are flagged red in the table and skipped. Everything else is pushed.

## Placeholders

| Write | Result |
|-------|--------|
| `"system_id": "{{name}}"` | Text from the `name` column |
| `"ssid": "Site-{{store}}-guest"` | Placeholder inside longer text |
| `"vrid": {{vrid}}` | No quotes: whole numbers, decimals, true/false and null become JSON values |
| `"vrid": "{{vrid\|int}}"` | Explicit type. Filters: `str` `int` `float` `bool` `json` `auto` |

Column names match ignoring case. The template may be the bare diff `[ {updates}, [removals] ]`
that View Pending Changes shows, `{"configuration": [...]}`, or a plain updates object.

**Empty CSV cell** setting: skip that router with an error (default), send an empty value, or
leave that setting out of the config.

**Also set custom1 / custom2** copies CSV columns named `custom1` and `custom2` into the router's
NCM Custom 1 and Custom 2 fields.

## What is sent

- Each router gets a **PATCH** to `/configuration_managers/{id}/` containing only the settings in
  the template. Nothing else in the device config is touched, including passwords you did not list.
- Values that read back as `*` are dropped by the SDK session before sending, in both modes.
- **Replace entire config (PUT)** is an opt-in checkbox for the rare case where you want to
  overwrite each router's whole device-level config with the template. Settings the template
  leaves out, including passwords you did not list, are reset to the group or default value.
  It is off on every page load, turns the Push button red, and requires typing `REPLACE` to
  confirm. The log records the mode for every run.
- Eight routers run at a time. Transient errors (408, 429, 5xx, dropped connections) are retried
  with exponential backoff.
- **Success means NCM accepted the change** (HTTP 202). Each router applies it at its next sync.

## Logs

Every run writes `logs/bulk_config_<date>_<time>.log` beside the app (ignored by git). It records
the template, the exact settings sent to each router, and the outcome. Values under password,
PSK, secret, token, community and key settings are redacted, and any secret that an NCM error
message echoes back is masked. Download the current run's log from the page.

## Files

- `serve.py`: FastAPI server, NCM calls, job runner.
- `bulk_logic.py`: CSV parsing, placeholders, rendering and redaction, with no network access.
- `index.html`: the UI.
- `requirements.txt`: what this app imports.

Nothing is saved when the page closes. Passwords in the CSV and template stay in your browser and
in this local server.
