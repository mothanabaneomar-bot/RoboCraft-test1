/** @OnlyCurrentDoc */
// Owner-operated, bound to one dedicated JUDGE copy. No access to the local agent.
const JUDGE_PINS = {
  "JUDGE - RoboCraft Demo Supplier Offers": "3d5fc7d572946827c1033e4e77a1492ade79f6140d4ca7bb3295558bf48b6a97",
  "JUDGE - RoboCraft-A": "2957a5962140d83d2681cd456ea62a9c9b6e8e579271d81adf1c2b4ea660cd15",
  "JUDGE - RoboCraft-Conflict": "3e5e55381f842262e5755ede8ef820e0a47516f53503be5555ee21f649746fa4",
  "JUDGE - RoboCraft-L": "97885bd27406fbc390aa94b626fdea94227302e81ffc33901d7d4013f44fc8ae",
  "JUDGE - RoboCraft-M": "dae693eb679b1d08e5ff442f4d35fa0bbd70f849221e0c982ae5fa67b5c8ea4d",
  "JUDGE - RoboCraft-S": "392ecf24545bafec7445d72760502ed1b29733ed1c368304caefba671fa368d2"
};
const DAY_MS = 86400000;

function moveDates_(rows, days) {
  return rows.map((row, index) => {
    const next = row.slice();
    if (index) {
      for (const col of [10, 11, 12, 14, 15]) {
        const text = row[col];
        if (!/^\d{4}-\d\d-\d\d(?:T\d\d:\d\d:\d\dZ)?$/.test(text))
          throw Error('Expected ISO text');
        const instant = new Date(text.slice(0, 10) + 'T00:00:00Z');
        if (instant.toISOString().slice(0, 10) !== text.slice(0, 10)) throw Error('Invalid date');
        next[col] = new Date(instant.getTime() + days * DAY_MS).toISOString().slice(0, 10) + text.slice(10);
      }
    }
    return next;
  });
}

function digest_(rows) {
  const bytes = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256,
                                        JSON.stringify(rows), Utilities.Charset.UTF_8);
  return bytes.map(v => ('0' + (v & 255).toString(16)).slice(-2)).join('');
}

function plan_(name, rows, today) {
  if (!Object.prototype.hasOwnProperty.call(JUDGE_PINS, name) ||
      rows.length < 2 || rows.some(r => r.length !== 20 || r.some(v => typeof v !== 'string')))
    throw Error('Use a dedicated JUDGE copy with plain text only');
  const day = iso => Date.parse(iso.slice(0, 10) + 'T00:00:00Z') / DAY_MS;
  const shift = day('2026-12-14') - day(rows[1][14]);
  const original = moveDates_(rows, shift);
  if (digest_(original) !== JUDGE_PINS[name])
    throw Error('Unexpected content or date offsets. No change.');
  return moveDates_(original, day(today) - day('2026-12-14'));
}

// Run once on the copy, then schedule this same function with a time-driven trigger.
function prepareJudgeOffers() {
  const lock = LockService.getDocumentLock();
  lock.waitLock(15000);
  try {
    const file = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = file.getSheetByName('offers');
    if (!sheet || file.getSheets().length !== 1 || sheet.getLastColumn() !== 20 ||
        sheet.getLastRow() > 335 || sheet.getLastRow() < 2) throw Error('Not a judge copy');
    const area = sheet.getDataRange();
    const read = () => {
      if (area.getFormulas().some(row => row.some(Boolean))) throw Error('Formulas forbidden');
      return area.getValues();
    };
    const rows = read();
    const today = Utilities.formatDate(new Date(), 'Asia/Amman', 'yyyy-MM-dd');
    const next = plan_(file.getName(), rows, today);
    if (digest_(rows) === digest_(next)) return;
    if (digest_(read()) !== digest_(rows)) throw Error('Concurrent edit');
    // K:P includes the verified, unchanged source reference N. One rectangular write.
    sheet.getRange(2, 11, rows.length - 1, 6).setNumberFormat('@')
      .setValues(next.slice(1).map(r => r.slice(10, 16)));
    SpreadsheetApp.flush();
    if (digest_(read()) !== digest_(next)) throw Error('Check result before use');
  } finally {
    lock.releaseLock();
  }
}
