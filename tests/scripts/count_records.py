"""Copy of the approved demo script used by the test registry (tests point scripts_dir here)."""
import csv
import hashlib
import json
import sys

path, has_header = sys.argv[1], sys.argv[2] == "true"
with open(path, "rb") as f:
    data = f.read()
rows = [r for r in csv.reader(data.decode("utf-8").splitlines()) if r]
count = len(rows) - (1 if has_header and rows else 0)
print(json.dumps({"records": count, "input_sha256": hashlib.sha256(data).hexdigest()}))
