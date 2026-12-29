"""Read just the top-level schema lifecycle fields, in one Mongo shell invocation."""
import json
import subprocess

from org.metadatacenter.version_consistency import COLLECTIONS, FIELDS
from org.metadatacenter.worker.StoreWorker import STORE_URI_VARIABLE, StoreWorker


class InventoryError(RuntimeError):
    """Safe to report without disclosing the shell's output or connection settings."""


# A cursor over a nonexistent collection also returns zero rows. Check membership
# explicitly and finish each cursor with a count, even for a genuinely empty store.
SCRIPT = """
var address = typeof process === "undefined" ? _getEnv("%s") : process.env["%s"];
var store = connect(address);
var names = %s;
var projection = %s;
var present = store.getCollectionNames();
for (var i = 0; i < names.length; i++) {
  var name = names[i];
  if (present.indexOf(name) < 0) {
    print(JSON.stringify([name, "absent"]));
    continue;
  }
  var cursor = store.getCollection(name).find({}, projection).batchSize(1000);
  var count = 0;
  var batch = [];
  while (cursor.hasNext()) {
    var doc = cursor.next();
    // A BSON object may serialize as a string. Preserve wrong types as invalid
    // without passing nested data (or any non-lifecycle content) to the caller.
    for (var field in doc) {
      if (doc[field] !== null && typeof doc[field] !== "string") doc[field] = false;
    }
    batch.push(doc);
    count++;
    if (batch.length === 500) {
      print(JSON.stringify([name, batch]));
      batch = [];
    }
  }
  if (batch.length) print(JSON.stringify([name, batch]));
  print(JSON.stringify([name, count]));
}
"""


def parse_inventory(output):
    inventory = {}
    lines = iter(output.split('\n'))
    for name in COLLECTIONS.values():
        documents = []
        try:
            while True:
                record = json.loads(next(lines))
                if not isinstance(record, list) or len(record) != 2 or record[0] != name:
                    raise ValueError
                batch = record[1]
                if batch == 'absent' and not documents:
                    break
                if type(batch) is int and batch == len(documents):
                    inventory[name] = documents
                    break
                if not isinstance(batch, list) or not batch or not all(
                        isinstance(doc, dict) and doc.keys() <= {'@id', *FIELDS} for doc in batch):
                    raise ValueError
                documents.extend(batch)
        except (ValueError, StopIteration, RecursionError):
            raise InventoryError(f'Incomplete or malformed MongoDB scan for {name}. Check collection access.') from None
    if any(line.strip() for line in lines):
        raise InventoryError('Unexpected MongoDB output after the final collection.')
    return inventory


def read_documents(environment):
    uri, missing = StoreWorker._connection(environment)
    if missing:
        raise InventoryError('The selected profile sets no ' + ', '.join(missing))
    shell = StoreWorker._shell()
    if not shell:
        raise InventoryError('Install mongosh to read the MongoDB lifecycle fields.')
    script = SCRIPT % (STORE_URI_VARIABLE, STORE_URI_VARIABLE, json.dumps(list(COLLECTIONS.values())),
                       json.dumps({'_id': 0, '@id': 1, **dict.fromkeys(FIELDS, 1)}))
    child = {k: environment[k] for k in ('PATH', 'HOME', 'TMPDIR', 'LANG') if k in environment}
    child.update({STORE_URI_VARIABLE: uri + '?directConnection=true', 'MONGOSH_DISABLE_TELEMETRY': '1'})
    try:
        result = subprocess.run([shell, '--nodb', '--norc', '--quiet', '--eval', script],
                                env=child, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, encoding='utf-8', timeout=180)
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
        raise InventoryError(f'MongoDB scan failed ({type(error).__name__}). Check mongosh and store access.') from None
    if result.returncode:
        raise InventoryError('MongoDB scan failed. Check the selected profile, availability and read permissions.')
    return parse_inventory(result.stdout)
