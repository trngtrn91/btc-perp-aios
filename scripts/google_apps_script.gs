/**
 * BTCPERP.OS — 2-Minute Google Sheets Webhook Receiver
 *
 * Setup:
 * 1. Open your Google Sheet -> Extensions -> Apps Script
 * 2. Paste this entire file, replace SECRET_TOKEN below with a random string
 * 3. Click Deploy -> New deployment -> Web app
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 4. Copy the Web app URL into btc-perp-aios/.env:
 *    GOOGLE_SHEETS_WEBHOOK_URL=https://script.google.com/macros/s/.../exec
 *    GOOGLE_SHEETS_WEBHOOK_SECRET=<your-secret-token>
 */

const SECRET_TOKEN = "CHANGE_ME_TO_A_RANDOM_SECRET";

function doPost(e) {
  try {
    const body = JSON.parse(e.postData.contents);
    if (SECRET_TOKEN && body.secret !== SECRET_TOKEN) {
      return jsonOut({ ok: false, error: "Invalid secret token" });
    }

    const tabName = body.tab_name || "Trade_Log";
    const key = String(body.idempotency_key || "");
    const rowObj = body.row || {};

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    let sheet = ss.getSheetByName(tabName);
    if (!sheet) {
      sheet = ss.insertSheet(tabName);
    }

    const keys = ["idempotency_key"].concat(Object.keys(rowObj));
    if (sheet.getLastRow() === 0) {
      sheet.appendRow(keys);
      sheet.getRange(1, 1, 1, keys.length).setFontWeight("bold");
      sheet.setFrozenRows(1);
    }

    // Idempotency check on column A so retries never create duplicate rows
    const lastRow = sheet.getLastRow();
    if (key && lastRow > 1) {
      const existingKeys = sheet.getRange(2, 1, lastRow - 1, 1).getValues().flat();
      if (existingKeys.indexOf(key) !== -1) {
        return jsonOut({ ok: true, duplicate: true });
      }
    }

    const headers = sheet.getRange(1, 1, 1, sheet.getLastColumn()).getValues()[0];
    const rowValues = headers.map((h) => (h === "idempotency_key" ? key : (rowObj[h] ?? "")));
    sheet.appendRow(rowValues);

    return jsonOut({ ok: true, tab: tabName, key: key });
  } catch (err) {
    return jsonOut({ ok: false, error: String(err) });
  }
}

function jsonOut(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(
    ContentService.MimeType.JSON
  );
}
